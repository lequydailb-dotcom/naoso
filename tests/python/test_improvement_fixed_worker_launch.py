"""Fixed worker factory, exercised with engineering fixtures only.

Nothing here runs the SDK, the CLI or an account.
"""

from _paths import ROOT, SERVER  # noqa: F401

import ctypes
import hashlib
import importlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

JOB_HANDLE = 10


def stdio_handles():
    return {'stdin': 11, 'stdout': 12, 'stderr': 13}


def component(test):
    test.assertIsNotNone(
        importlib.util.find_spec('improvement_fixed_worker_launch'), 'fixed worker factory missing'
    )
    return importlib.import_module('improvement_fixed_worker_launch')


def policy():
    executable_pin = {
        'path': r'C:\Python\python.exe',
        'sha256': 'a' * 64,
        'volume_serial_64': 1,
        'file_id_128': 'b' * 32,
    }
    dll_pin = {**executable_pin, 'path': r'C:\Python\python313.dll'}
    source_files = {
        'improvement_native_bootstrap.py': 'c' * 64,
        'improvement_native_image.py': 'd' * 64,
        'improvement_worker.py': 'e' * 64,
    }
    return {
        'version': 1,
        'scratch': r'C:\scratch',
        'bootstrap': {
            'version': 1,
            'entrypoint': 'trial',
            'runtime': {'executable': executable_pin, 'dll': dll_pin},
            'source': {'root': r'C:\source', 'files': source_files},
            'imports': {'site_packages': r'C:\packages', 'files': {}},
        },
    }


class StrSubclass(str):
    """Not the built-in str type the policy insists on."""


class FixedWorkerContractTests(unittest.TestCase):
    def build(self, launch_policy=None, **options):
        options.setdefault('job_handle', JOB_HANDLE)
        options.setdefault('stdio', stdio_handles())
        return component(self).FixedWorkerLaunch(
            policy() if launch_policy is None else launch_policy, **options
        )

    def assert_refused(self, launch_policy=None, **options):
        with self.assertRaises((ValueError, TypeError)):
            self.build(launch_policy, **options)

    def test_closed_policy_and_borrowed_capabilities_are_defensively_copied(self):
        launch_policy = policy()
        stdio = stdio_handles()
        owner = self.build(launch_policy, stdio=stdio)
        # Editing the caller's dicts afterwards cannot reach into the owner.
        launch_policy['bootstrap']['entrypoint'] = 'operation'
        stdio['stdin'] = 99
        self.assertFalse(owner.created)
        self.assertIsNone(owner.capabilities)
        self.assertFalse(owner.temporary_duplicates_closed)
        owner.close()
        with self.assertRaises((ValueError, OSError)):
            owner.launch()

    def test_version_types_additional_authority_and_arbitrary_dispatch_refuse(self):
        extra_authority = [
            {'version': True},
            {'version': 2},
            {'argv': ['other.py']},
            {'env': {'TOKEN': 'private'}},
            {'model': 'private'},
            {'cwd': r'C:\elsewhere'},
            {'parent_process': 20},
        ]
        for override in extra_authority:
            with self.subTest(change=override):
                self.assert_refused({**policy(), **override})
        # Only the trial entrypoint may be launched by this factory.
        for entrypoint in ('guardian', 'other', True):
            launch_policy = policy()
            launch_policy['bootstrap']['entrypoint'] = entrypoint
            with self.subTest(entry=entrypoint):
                self.assert_refused(launch_policy)

    def test_pin_file_paths_hashes_and_builtin_only_contract_refuse(self):
        unsafe_roots = (
            'relative',
            r'\\server\share\file',
            r'C:\source\..\evil',
            'C:\\bad\x00x',
            'C:\\bad\ud800',
            r'C:\source:stream',
        )
        for root in unsafe_roots:
            launch_policy = policy()
            launch_policy['bootstrap']['source']['root'] = root
            with self.subTest(path=repr(root)):
                self.assert_refused(launch_policy)

        def bad_hash(doc):
            doc['bootstrap']['source']['files']['improvement_worker.py'] = 'X' * 64

        def bool_identity(doc):
            doc['bootstrap']['runtime']['dll']['volume_serial_64'] = True

        def subclassed_scratch(doc):
            doc['scratch'] = StrSubclass(doc['scratch'])

        for name, corrupt in (
            ('hash', bad_hash),
            ('identity', bool_identity),
            ('subclass', subclassed_scratch),
        ):
            launch_policy = policy()
            corrupt(launch_policy)
            with self.subTest(mutation=name):
                self.assert_refused(launch_policy)

    def test_metadata_work_stdio_aliases_nonhandles_and_additional_roles_refuse(self):
        bad_stdio_sets = (
            {'stdin': 11, 'stdout': 12},
            {'stdin': 11, 'stdout': 12, 'stderr': 13, 'control': 14},
            {'stdin': True, 'stdout': 12, 'stderr': 13},
            {'stdin': 11, 'stdout': 11, 'stderr': 13},
            {'stdin': JOB_HANDLE, 'stdout': 12, 'stderr': 13},
            {'stdin': -1, 'stdout': 12, 'stderr': 13},
        )
        for stdio in bad_stdio_sets:
            with self.subTest(stdio=stdio):
                self.assert_refused(stdio=stdio)
        for metadata in ({'read': 14}, {'socket': 15}, [], True):
            with self.subTest(metadata=metadata):
                self.assert_refused(metadata=metadata)

    @unittest.skipIf(os.name == 'nt', 'Linux import/refusal contract')
    def test_linux_import_is_safe_and_launch_refuses_explicitly(self):
        owner = self.build()
        with self.assertRaises(OSError):
            owner.launch()
        owner.close()


# The worker stub the bootstrap slot is replaced with. It records how it was started and
# confirms that neither the job handle nor the control pipe leaked into it.
WORKER_STUB = """import ctypes,json,os,sys
k=ctypes.WinDLL('kernel32',use_last_error=True)
k.QueryInformationJobObject.argtypes=[ctypes.c_void_p,ctypes.c_int,ctypes.c_void_p,ctypes.c_ulong,ctypes.c_void_p]
k.QueryInformationJobObject.restype=ctypes.c_int
k.GetNamedPipeInfo.argtypes=[ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p]
k.GetNamedPipeInfo.restype=ctypes.c_int
accounting=ctypes.create_string_buffer(48)
probe=[bool(k.QueryInformationJobObject(EXPECT_ABSENT[0],1,accounting,len(accounting),None)),
 bool(k.GetNamedPipeInfo(EXPECT_ABSENT[1],None,None,None,None))]
value={'isolated':sys.flags.isolated,'no_site':sys.flags.no_site,'no_bytecode':sys.dont_write_bytecode,
 'site_loaded':'site' in sys.modules,'cwd':os.getcwd(),'home':os.environ.get('HOME'),
 'private':os.environ.get('FIXED_FACTORY_SECRET'),'absent':probe}
with open(os.path.join(os.path.dirname(__file__),'marker.json'),'w',encoding='utf-8') as f:json.dump(value,f)
os.write(1,b'FIXED_WORKER_MARKER\\n')
"""

DBG_CONTINUE = 0x00010002
DBG_EXCEPTION_NOT_HANDLED = 0x80010001
BREAKPOINT_CODES = (0x80000003, 0x80000004)
EXCEPTION_EVENT = 1
CREATE_PROCESS_EVENT = 3
EXIT_PROCESS_EVENT = 5
LOAD_DLL_EVENT = 6
JOB_LIMIT_KILL_ON_CLOSE = 0x2000
EXTENDED_LIMIT_INFO_CLASS = 9
HANDLE_FLAG_INHERIT = 1
HANDLE_FLAG_PROTECT_FROM_CLOSE = 2


def kernel32():
    from ctypes import wintypes as W

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.SetHandleInformation.argtypes = [W.HANDLE, W.DWORD, W.DWORD]
    kernel.SetHandleInformation.restype = W.BOOL
    return kernel


@unittest.skipUnless(os.name == 'nt', 'Actual Windows CreateProcessW/JOB_LIST engineering fixture')
class FixedWorkerWindowsTests(unittest.TestCase):
    def setUp(self):
        self.mod = component(self)
        from improvement_native_capture_win32 import backend
        from improvement_native_bootstrap import _runtime_paths
        import improvement_native_image as image
        import msvcrt

        self.debug = backend()
        self.api = self.mod._backend()
        self.image = image
        self.msvcrt = msvcrt

        # A short temp root keeps every guarded path under MAX_PATH.
        local_appdata = os.environ.get('LOCALAPPDATA', str(Path.home() / 'AppData/Local'))
        scratch_dir = tempfile.TemporaryDirectory(prefix='jf-', dir=Path(local_appdata) / 'Temp')
        self.addCleanup(scratch_dir.cleanup)
        self.root = Path(scratch_dir.name)
        source = self.root / 's'
        packages = self.root / 'p'
        for folder in (source, packages, self.root / 'scratch'):
            folder.mkdir()
        self.marker = source / 'marker.json'

        self.job = self.make_work()
        self.control_r, self.control_w = os.pipe()
        self.addCleanup(os.close, self.control_r)
        self.addCleanup(os.close, self.control_w)
        absent_handles = [self.job, msvcrt.get_osfhandle(self.control_w)]
        stub = 'EXPECT_ABSENT=' + repr(absent_handles) + '\n' + WORKER_STUB
        (source / 'improvement_native_bootstrap.py').write_text(stub, encoding='utf-8')
        (source / 'improvement_native_image.py').write_bytes(
            (SERVER / 'improvement_native_image.py').read_bytes()
        )
        (source / 'improvement_worker.py').write_text('# fixed selected entry\n', encoding='utf-8')

        def runtime_pin(path):
            digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
            with image.ImageReadGuard(path, digest) as guard, open(path, 'rb') as handle:
                identity = guard.compare_file_handle(msvcrt.get_osfhandle(handle.fileno()))[
                    'actual'
                ]
            pin = {key: identity[key] for key in ('sha256', 'volume_serial_64', 'file_id_128')}
            pin['path'] = path
            return pin

        source_digests = {
            item.name: hashlib.sha256(item.read_bytes()).hexdigest() for item in source.iterdir()
        }
        self.policy = {
            'version': 1,
            'scratch': str(self.root / 'scratch'),
            'bootstrap': {
                'version': 1,
                'entrypoint': 'trial',
                'runtime': {name: runtime_pin(path) for name, path in _runtime_paths().items()},
                'source': {'root': str(source), 'files': source_digests},
                'imports': {'site_packages': str(packages), 'files': {}},
            },
        }

        self.input_r, self.input_w = os.pipe()
        self.output_r, self.output_w = os.pipe()
        self.error_r, self.error_w = os.pipe()
        for fd in (
            self.input_r,
            self.input_w,
            self.output_r,
            self.output_w,
            self.error_r,
            self.error_w,
        ):
            self.addCleanup(os.close, fd)
        self.stdio = {
            'stdin': msvcrt.get_osfhandle(self.input_r),
            'stdout': msvcrt.get_osfhandle(self.output_w),
            'stderr': msvcrt.get_osfhandle(self.error_w),
        }
        self.owners = []
        self.debug_states = {}
        self.addCleanup(self.tidy_owners)

    @property
    def worker_file(self):
        return Path(self.policy['bootstrap']['source']['root']) / 'improvement_worker.py'

    def make_work(self, *, kill=True, inherit=False):
        """Create a real job object, optionally kill-on-close and inheritable."""
        from ctypes import wintypes as W

        class BasicLimits(ctypes.Structure):
            _fields_ = [
                ('process', ctypes.c_longlong),
                ('job', ctypes.c_longlong),
                ('flags', W.DWORD),
                ('min', ctypes.c_size_t),
                ('max', ctypes.c_size_t),
                ('active', W.DWORD),
                ('affinity', ctypes.c_size_t),
                ('priority', W.DWORD),
                ('scheduling', W.DWORD),
            ]

        class IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in ('a', 'b', 'c', 'd', 'e', 'f')]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [
                ('basic', BasicLimits),
                ('io', IoCounters),
                ('process_mem', ctypes.c_size_t),
                ('job_mem', ctypes.c_size_t),
                ('peak_process', ctypes.c_size_t),
                ('peak_job', ctypes.c_size_t),
            ]

        kernel = kernel32()
        kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, W.LPCWSTR]
        kernel.CreateJobObjectW.restype = W.HANDLE
        kernel.SetInformationJobObject.argtypes = [W.HANDLE, ctypes.c_int, ctypes.c_void_p, W.DWORD]
        kernel.SetInformationJobObject.restype = W.BOOL
        job = kernel.CreateJobObjectW(None, None)
        self.assertTrue(job)
        self.addCleanup(self.debug.close, job)
        limits = ExtendedLimits()
        limits.basic.flags = JOB_LIMIT_KILL_ON_CLOSE if kill else 0
        self.assertTrue(
            kernel.SetInformationJobObject(
                job, EXTENDED_LIMIT_INFO_CLASS, ctypes.byref(limits), ctypes.sizeof(limits)
            )
        )
        self.assertTrue(kernel.SetHandleInformation(job, HANDLE_FLAG_INHERIT, int(inherit)))
        return job

    def owner(self, **options):
        owner = self.mod.FixedWorkerLaunch(
            self.policy,
            job_handle=options.pop('job_handle', self.job),
            stdio=options.pop('stdio', self.stdio),
            **options,
        )
        self.owners.append(owner)
        return owner

    def launch_refused(self, owner):
        """Launch must fail; returns the raised error for further checks."""
        with self.assertRaises(OSError) as caught:
            owner.launch()
        return caught.exception

    def assert_refused_before_create(self, owner):
        self.launch_refused(owner)
        self.assertFalse(owner.created)
        owner.close()

    def protect_close(self, handle, protected):
        flag = HANDLE_FLAG_PROTECT_FROM_CLOSE
        self.assertTrue(kernel32().SetHandleInformation(handle, flag, flag if protected else 0))

    def native_close_failure_once(self, real_close, failed_handles):
        """A close replacement whose first call fails for real: the handle is protected."""

        def close(handle):
            if failed_handles:
                return real_close(handle)
            failed_handles.append(handle)
            self.protect_close(handle, True)
            try:
                return real_close(handle)
            finally:
                self.protect_close(handle, False)

        return close

    def drain(self, owner, *, allow=False):
        """Act as the debugger: resume the child, kill it unless allowed, and wait for exit."""
        caps = owner.capabilities
        if caps is None:
            return
        state = self.debug_states.setdefault(
            owner, {'resumed': False, 'terminated': False, 'exit': False}
        )
        if not state['resumed']:
            self.debug.enable_kill()
            self.assertEqual(self.debug.resume(caps['thread_handle']), 1)
            state['resumed'] = True
        if not (allow or state['terminated'] or state['exit']):
            self.debug.terminate(caps['process_handle'])
            state['terminated'] = True

        deadline = time.monotonic() + 8
        while not state['exit']:
            event = self.debug.next_event()
            if event is None:
                if time.monotonic() > deadline:
                    self.fail('test root debug drain deadline')
                time.sleep(0.002)
                continue
            self.assertEqual(event.pid, caps['pid'])
            # File handles the debugger receives for the image and each DLL are ours to close.
            if event.code == CREATE_PROCESS_EVENT and event.data.create.file:
                self.debug.close(event.data.create.file)
            if event.code == LOAD_DLL_EVENT and event.data.dll.file:
                self.debug.close(event.data.dll.file)
            is_breakpoint = (
                event.code == EXCEPTION_EVENT
                and event.data.exception.record.code in BREAKPOINT_CODES
            )
            unhandled = event.code == EXCEPTION_EVENT and not is_breakpoint
            self.debug.continue_event(
                event, DBG_EXCEPTION_NOT_HANDLED if unhandled else DBG_CONTINUE
            )
            state['exit'] = event.code == EXIT_PROCESS_EVENT
        while not self.debug.wait(caps['process_handle']):
            if time.monotonic() > deadline:
                self.fail('test process object exit deadline')
            time.sleep(0.002)

    def tidy_owners(self):
        for owner in self.owners:
            still_running = (
                owner.created
                and owner.capabilities is not None
                and not self.debug.wait(owner.capabilities['process_handle'])
            )
            if still_running:
                self.drain(owner)
            owner.close()

    def interrupt_after(self, method_name, record=None):
        """Patch an api method so the real call succeeds and then a KeyboardInterrupt lands."""
        real_method = getattr(self.api, method_name)

        def succeed_then_interrupt(*args):
            outcome = real_method(*args)
            if record is not None:
                record(outcome, args)
            raise KeyboardInterrupt('controlled ' + method_name + '-return interruption')

        return patch.object(self.api, method_name, side_effect=succeed_then_interrupt)

    def test_actual_work_membership_precedes_any_resume_and_fixed_stub_runs(self):
        owner = self.owner()
        with patch.dict(os.environ, {'FIXED_FACTORY_SECRET': 'never-copy'}):
            owner.launch()
        caps = owner.capabilities
        self.assertEqual(
            set(caps), {'process_handle', 'thread_handle', 'pid', 'tid', 'birth', 'thread_birth'}
        )
        # The child sits suspended inside the job: nothing has run yet.
        self.assertTrue(self.api.in_job(caps['process_handle'], self.job))
        self.assertFalse(self.marker.exists())
        self.assertTrue(owner.temporary_duplicates_closed)
        handed_out = owner.capabilities
        handed_out['pid'] = 1
        self.assertEqual(owner.capabilities['pid'], caps['pid'])
        with self.assertRaises(OSError):
            owner.close()

        self.drain(owner, allow=True)
        self.assertEqual(os.read(self.output_r, 4096), b'FIXED_WORKER_MARKER\n')
        observed = json.loads(self.marker.read_text(encoding='utf-8'))
        self.assertEqual(
            observed,
            {
                'isolated': 1,
                'no_site': 1,
                'no_bytecode': True,
                'site_loaded': False,
                'cwd': self.policy['bootstrap']['source']['root'],
                'home': self.policy['scratch'],
                'private': None,
                'absent': [False, False],
            },
        )
        owner.close()
        self.assertIsNone(owner.capabilities)
        self.assertTrue(self.api.handle_flags(self.job) == 0)
        # The borrowed stdio handles are still open after close.
        for handle in self.stdio.values():
            self.api.handle_flags(handle)

    def test_non_kill_or_inheritable_or_nonempty_work_refuses_without_creation(self):
        for job in (self.make_work(kill=False), self.make_work(inherit=True)):
            owner = self.owner(job_handle=job)
            error = self.launch_refused(owner)
            self.assertIs(error.owner, owner)
            self.assertFalse(owner.created)
            owner.close()

        # A job that already holds a worker is not empty, so a second launch is refused.
        first = self.owner()
        first.launch()
        second = self.owner()
        self.launch_refused(second)
        self.assertFalse(second.created)
        self.drain(first)
        first.close()
        second.close()

    def test_disk_stdio_and_wrong_direction_pipe_refuse(self):
        with open(self.marker, 'wb') as disk_file:
            disk_stdin = {**self.stdio, 'stdin': self.msvcrt.get_osfhandle(disk_file.fileno())}
            self.assert_refused_before_create(self.owner(stdio=disk_stdin))
        write_end_as_stdin = {**self.stdio, 'stdin': self.msvcrt.get_osfhandle(self.input_w)}
        self.assert_refused_before_create(self.owner(stdio=write_end_as_stdin))

    def test_declared_bytes_and_runtime_identity_drift_refuse_before_create(self):
        dll_pin = self.policy['bootstrap']['runtime']['dll']
        real_file_id = dll_pin['file_id_128']
        dll_pin['file_id_128'] = '0' * 32
        self.assert_refused_before_create(self.owner())
        dll_pin['file_id_128'] = real_file_id

        self.worker_file.write_text('drift\n', encoding='utf-8')
        self.assert_refused_before_create(self.owner())

    def test_native_attribute_failure_refuses_without_fallback_and_keeps_account_owner(self):
        owner = self.owner()
        with patch.object(self.api, 'attributes', side_effect=OSError('PRIVATE_ATTRIBUTE_FAILURE')):
            error = self.launch_refused(owner)
        self.assertIs(error.owner, owner)
        self.assertNotIn('PRIVATE_ATTRIBUTE_FAILURE', str(error))
        self.assertFalse(owner.created)
        owner.close()
        for handle in self.stdio.values():
            self.api.handle_flags(handle)

    def test_post_create_close_failure_retains_unparsed_root_and_retries_after_terminal(self):
        owner = self.owner()
        failing_close = self.native_close_failure_once(self.api.close, [])
        with patch.object(self.api, 'close', side_effect=failing_close):
            error = self.launch_refused(owner)
        self.assertIs(error.owner, owner)
        self.assertTrue(owner.created)
        self.assertFalse(owner.temporary_duplicates_closed)
        self.assertTrue(self.api.in_job(owner.capabilities['process_handle'], self.job))
        self.assertFalse(self.marker.exists())
        # The child is still alive, so close refuses until it has been drained.
        with self.assertRaises(OSError):
            owner.close()
        self.drain(owner)
        owner.close()
        self.assertIsNone(owner.capabilities)

    def test_failed_post_create_observation_keeps_root_and_guarded_bytes_until_terminal(self):
        owner = self.owner()
        with patch.object(self.api, 'in_job', return_value=False):
            error = self.launch_refused(owner)
        self.assertIs(error.owner, owner)
        self.assertTrue(owner.created)
        with self.assertRaises(PermissionError):
            self.worker_file.write_text('refused', encoding='utf-8')
        self.assertTrue(self.api.in_job(owner.capabilities['process_handle'], self.job))
        self.drain(owner)
        owner.close()
        self.worker_file.write_text('released', encoding='utf-8')

    def test_terminal_unparsed_handle_close_failure_can_retry_without_dropping_handle(self):
        owner = self.owner()
        owner.launch()
        self.drain(owner)
        failed_handles = []
        failing_close = self.native_close_failure_once(self.api.close, failed_handles)
        with patch.object(self.api, 'close', side_effect=failing_close):
            with self.assertRaises(OSError) as caught:
                owner.close()
        self.assertIs(caught.exception.owner, owner)
        self.assertEqual(owner.capabilities['thread_handle'], failed_handles[0])
        owner.close()
        self.assertIsNone(owner.capabilities)

    def test_interrupted_native_success_adopts_populated_process_information(self):
        owner = self.owner()
        with self.interrupt_after('create'):
            error = self.launch_refused(owner)
        self.assertIs(error.owner, owner)
        self.assertTrue(owner.created)
        self.assertTrue(self.api.in_job(owner.capabilities['process_handle'], self.job))
        self.drain(owner)
        owner.close()

    def test_interrupted_duplicate_success_keeps_real_pipe_capability_for_close(self):
        owner = self.owner()
        duplicated = []

        def record_handle(outcome, args):
            duplicated.append(outcome if len(args) == 1 else args[1].value)

        with self.interrupt_after('duplicate', record_handle):
            error = self.launch_refused(owner)
        self.assertIs(error.owner, owner)
        self.assertFalse(owner.created)
        self.assertEqual(len(duplicated), 1)
        self.assertEqual(self.api.handle_flags(duplicated[0]) & HANDLE_FLAG_INHERIT, 1)
        owner.close()
        # After close the duplicate must be gone; if it is still valid the owner leaked it.
        try:
            self.api.handle_flags(duplicated[0])
        except OSError:
            pass
        else:
            self.api.close(duplicated[0])
            self.fail('interrupted successful DuplicateHandle was not owned for close')

    def test_interrupted_attribute_success_keeps_initialized_storage_for_remove(self):
        owner = self.owner()
        attribute_lists = []

        def record_storage(outcome, args):
            attribute_lists.append(outcome if len(args) == 2 else args[2])

        with self.interrupt_after('attributes', record_storage):
            error = self.launch_refused(owner)
        self.assertIs(error.owner, owner)
        self.assertFalse(owner.created)
        storage = attribute_lists[0]
        self.assertTrue(storage.live)
        owner.close()
        if storage.live:
            storage.close()
            self.fail('interrupted initialized attributes were not owned for delete')

    def test_oserror_after_real_close_keeps_unknown_state_and_never_retries_handle(self):
        owner = self.owner()
        owner.launch()
        self.drain(owner)
        caps = owner.capabilities
        real_close = self.api.close
        closed_handles = []

        def close_then_raise(handle):
            closed_handles.append(handle)
            real_close(handle)
            raise OSError('controlled exception after successful native close')

        try:
            with patch.object(self.api, 'close', side_effect=close_then_raise):
                with self.assertRaises(OSError) as caught:
                    owner.close()
                self.assertIs(caught.exception.owner, owner)
                with self.assertRaises(OSError):
                    owner.close()
            self.api.handle_flags(caps['process_handle'])
            self.assertEqual(
                closed_handles.count(caps['thread_handle']),
                1,
                'unknown close result must not be retried',
            )
        finally:
            # Only this fixture knows the first real close worked and every source pin was
            # closed before it; production code has no way to infer that.
            real_close(caps['process_handle'])
            self.owners.remove(owner)


if __name__ == '__main__':
    unittest.main()
