import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    'collector', Path(__file__).resolve().parents[1] / 'bin/sysmon-collect.py')
collector = importlib.util.module_from_spec(spec)
spec.loader.exec_module(collector)


class GpuTests(unittest.TestCase):
    def setUp(self):
        self.gpu = collector.GpuSampler()
        self.gpu._smi = '/usr/bin/nvidia-smi'
        self.gpu._dev = '/gpu'

    def processes(self, text, code=0):
        with patch.object(collector.subprocess, 'run', return_value=
                          subprocess.CompletedProcess([], code, text)), \
                patch.object(collector, 'read_text', return_value=None):
            return self.gpu._processes()

    def test_device_in_non_zero_pci_domain(self):
        found = ['/sys/bus/pci/drivers/nvidia/000f:01:00.0']
        with patch.object(collector.glob, 'glob', return_value=found) as glob_mock:
            gpu = collector.GpuSampler()
        self.assertEqual(gpu._dev, found[0])
        self.assertNotIn('0000:', glob_mock.call_args[0][0])

    def test_process_list_is_refreshed_every_few_seconds(self):
        with patch.object(self.gpu, '_processes', side_effect=[['a'], ['b']]) as procs, \
                patch.object(collector.time, 'monotonic', side_effect=[100.0, 102.0, 105.0]):
            self.assertEqual(self.gpu._cached_processes(), ['a'])
            self.assertEqual(self.gpu._cached_processes(), ['a'])
            self.assertEqual(self.gpu._cached_processes(), ['b'])
        self.assertEqual(procs.call_count, 2)

    def test_graphics_compute_and_unavailable_metrics(self):
        rows = self.processes('''# gpu pid type sm mem enc dec jpg ofa fb ccpm command
# Idx # C/G % % % % % % MB MB name
0 42 G - - - - - - 647 0 chrome --type=g
0 43 C 80 2 - - - - 1024 0 python3
0 44 G 0 0 - - - - - - Xorg
''')
        self.assertEqual([r['pid'] for r in rows], [43, 42, 44])
        self.assertEqual(rows[0]['gpu'], 80)
        self.assertEqual(rows[1]['vram'], 647 * 1024 ** 2)
        self.assertIsNone(rows[1]['gpu'])
        self.assertIsNone(rows[2]['vram'])

    def test_older_driver_columns_and_no_processes(self):
        rows = self.processes('# gpu pid type sm mem enc dec fb command\n'
                              '0 42 G 10 0 - - 32 Xorg\n')
        self.assertEqual(rows[0]['vram'], 32 * 1024 ** 2)
        self.assertEqual(self.processes('# gpu pid type sm fb command\n'
                                        '0 - - - - -\n'), [])

    def test_unavailable_is_different_from_empty(self):
        self.assertIsNone(self.processes('Not supported', 1))
        self.assertIsNone(self.processes('Not supported'))
        with patch.object(collector.subprocess, 'run', side_effect=
                          subprocess.TimeoutExpired('nvidia-smi', 4)):
            self.assertIsNone(self.gpu._processes())

    def test_sleeping_gpu_is_never_queried(self):
        with patch.object(collector, 'read_text', return_value='suspended\n'), \
                patch.object(collector.subprocess, 'run') as run:
            self.assertEqual(self.gpu.sample()['state'], 'suspended')
            run.assert_not_called()

    def test_zero_vram_is_zero_percent(self):
        with patch.object(collector, 'read_text', return_value='active'), \
                patch.object(collector.subprocess, 'run', return_value=
                             subprocess.CompletedProcess([], 0, 'NVIDIA GPU, 0, 0, 1024, 45, 8')), \
                patch.object(self.gpu, '_processes', return_value=[]):
            self.assertEqual(self.gpu.sample()['mem_pct'], 0)


class AmdGpuTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dev = self.root / '0000:07:00.0'
        self.write('device', '0x15bf')
        self.write('revision', '0xc2')
        (self.dev / 'driver').symlink_to(self.root / 'amdgpu')
        for card in ('card1', 'card1-eDP-1', 'renderD128'):
            path = self.root / card
            path.mkdir()
            (path / 'device').symlink_to(self.dev)
        self.gpu = collector.AmdGpuSampler(str(self.root), str(self.root / 'missing.ids'))

    def write(self, path, value):
        file = self.dev / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(value)

    def test_discovers_only_card_and_reads_available_metrics(self):
        self.write('gpu_busy_percent', '100')
        self.write('mem_info_vram_used', '0')
        self.write('mem_info_vram_total', '536870912')
        self.write('mem_info_gtt_used', '123456')
        self.write('hwmon/hwmon9/temp1_input', '57500')

        gpu, = self.gpu.sample()
        self.assertEqual(gpu, {
            'present': True, 'state': 'active', 'name': 'Radeon 780M',
            'pci': '0000:07:00.0', 'util': 100, 'mem_used': 0,
            'mem_total': 536870912, 'gtt_used': 123456, 'temp': 57.5,
        })

    def test_unavailable_readings_and_suspended_device(self):
        self.write('gpu_busy_percent', '65535')
        gpu, = self.gpu.sample()
        self.assertIsNone(gpu['util'])
        self.assertIsNone(gpu['temp'])

        self.write('power/runtime_status', 'suspended')
        with patch.object(collector, 'read_int') as read_int:
            gpu, = self.gpu.sample()
            self.assertEqual(gpu['state'], 'suspended')
            read_int.assert_not_called()


class AmdGpuProcessTests(unittest.TestCase):
    def test_groups_devices_and_deduplicates_clients_before_computing_usage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sampler = collector.AmdGpuProcesses(tmp)
            first_gpu, second_gpu = '0000:07:00.0', '0000:08:00.0'
            gpus = [{'pci': pci, 'state': 'active'} for pci in (first_gpu, second_gpu)]

            def fdinfo(pid, fd, pci, client):
                proc = root / str(pid)
                for dirname in ('fd', 'fdinfo'):
                    (proc / dirname).mkdir(parents=True, exist_ok=True)
                (proc / 'comm').write_text('renderer')
                (proc / 'fd' / fd).symlink_to('/dev/dri/renderD128')
                return proc / 'fdinfo' / fd, (
                    f'drm-driver: amdgpu\ndrm-pdev: {pci}\ndrm-client-id: {client}\n')

            path, header = fdinfo(101, '8', first_gpu, 7)
            duplicate, _ = fdinfo(101, '9', first_gpu, 7)
            inherited, _ = fdinfo(102, '8', first_gpu, 7)
            other_card, other_header = fdinfo(101, '10', second_gpu, 7)
            for file in (path, duplicate, inherited):
                file.write_text(header + 'drm-memory-vram: 32 KiB\ndrm-engine-gfx: 100 ns\n')
            other_card.write_text(other_header + 'drm-total-vram: 0 KiB\n')

            with patch.object(collector.time, 'monotonic_ns',
                              side_effect=[0, 1, 5_000_000_000]), \
                    patch.object(collector, 'read_proc_cwd', return_value='/demo'):
                sampler.update(gpus)
                initial = gpus[0]['processes']
                self.assertIsNone(initial[0]['gpu'])
                for file in (path, duplicate, inherited):
                    file.write_text(header + 'drm-memory-vram: 32 KiB\n'
                                    'drm-engine-gfx: 2000000100 ns\n'
                                    'drm-engine-capacity-gfx: 2\n')
                sampler.update(gpus)
                self.assertIs(gpus[0]['processes'], initial)
                sampler.update(gpus)

            first, = gpus[0]['processes']
            second, = gpus[1]['processes']
            self.assertEqual((first['pid'], first['vram'], first['gpu']), (101, 32768, 20.0))
            self.assertEqual((second['pid'], second['vram'], second['gpu']), (101, 0, None))


if __name__ == '__main__':
    unittest.main()
