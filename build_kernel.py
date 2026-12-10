#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Build the Fogos Linux 7.3 kernel, vendor-6.18 modules, DT/DTBO, UAPI headers, and stage prebuilts."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile

HERE = Path(__file__).resolve().parent
VERSION = '7.3'

VENDOR_UAPI_DIRS = (
    'include/uapi',
    'techpack/display/include/uapi',
    'techpack/graphics/include/uapi',
    'techpack/securemsm/include/uapi',
    'techpack/dsp/include/uapi',
    'techpack/dataipa/drivers/platform/msm/include/uapi',
)


def parse_args():
    """Parse CLI arguments."""
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('board', nargs='?', default='FOGOS', type=str.upper, choices=('FOGOS',))
    p.add_argument('--workspace', type=Path, default=HERE.parent.parent)
    p.add_argument('-j', '--jobs', type=int, default=min(os.cpu_count() or 1, 192))
    p.add_argument('--llvm', type=Path, help='LLVM bin directory containing clang/ld.lld/llvm-strip')
    p.add_argument('--prebuilt', type=Path, help=f'Staging output directory (default: <ws>/prebuilt/BOARD/{VERSION})')
    p.add_argument('--android-tree', type=Path, help=f'Android root to update device/motorola/<dev>-kernel/{VERSION}')
    p.add_argument('--no-android-update', action='store_true', help='Skip auto-updating Android prebuilt repo')
    p.add_argument('--plan', action='store_true', help='Print resolved paths and steps without building')
    args = p.parse_args()
    if not 1 <= args.jobs <= 192:
        p.error('--jobs must be between 1 and 192')
    return args


def first_existing(candidates):
    """Return the first existing directory from candidates, or None."""
    for candidate in candidates:
        if candidate and candidate.is_dir():
            return candidate.resolve()
    return None


def read_names(path):
    """Read non-empty, non-comment module names from a load/blocklist file."""
    return [line.strip() for line in path.read_text().splitlines()
            if line.strip() and not line.lstrip().startswith('#')]


def mod_key(name):
    """Normalize kernel module filename to match modinfo dependency keys."""
    return Path(name).stem.replace('-', '_')


class Builder:
    """Orchestrates Linux 7.3 kernel + vendor-6.18 build and prebuilt staging."""

    def __init__(self, args):
        self.args = args
        ws = args.workspace.resolve()
        self.src = ws / 'src' if (ws / 'src/kernel-7.3').is_dir() else ws
        self.ws = self.src.parent if self.src.name == 'src' else ws
        self.board = args.board
        self.profile_dir = HERE / 'profiles' / self.board
        self.profile = json.loads((self.profile_dir / 'profile.json').read_text())

        self.kernel = self.src / 'kernel-7.3'
        self.vendor = self.src / 'vendor-6.18'
        self.dt_kernel = self.src / 'kernel-7.3-dt'
        self.dt_tech = self.src / 'dt'
        self.out = self.ws / 'out'
        self.kout = self.out / 'kernel'
        self.vout = self.out / 'vendor'
        self.prebuilt = (args.prebuilt or (self.ws / 'prebuilt' / self.board / VERSION)).resolve()

        self.llvm = self._find_llvm(args.llvm)
        self.kbt = first_existing([
            self.ws / 'prebuilts/kernel-build-tools/linux-x86/bin',
            self.ws.parent / 'prebuilts/kernel-build-tools/linux-x86/bin',
        ])
        self.bionic = first_existing([
            self.ws / 'tools/bionic',
            self.ws.parent / 'bionic',
        ])
        self.android_tree = self._find_android_tree(args)

        self.env = os.environ.copy()
        path_parts = [str(self.llvm)]
        if self.kbt:
            path_parts.append(str(self.kbt))
        path_parts.extend([self.env.get('PATH', ''), '/usr/sbin', '/sbin'])
        self.env['PATH'] = os.pathsep.join(p for p in path_parts if p)
        self.env.update(
            ARCH='arm64',
            LLVM='1',
            LLVM_IAS='1',
            KBUILD_BUILD_USER='missrais',
            KBUILD_BUILD_HOST='build',
            TMPDIR=str(self.out / 'tmp'),
        )
        self.available = {}

    def _find_llvm(self, override):
        if override:
            return override.resolve()
        env_dir = os.environ.get('LLVM_DIR')
        candidates = [
            Path(env_dir) if env_dir else None,
            self.ws / 'prebuilts/clang/clang-r596125/bin',
            self.ws.parent / 'prebuilts/clang/host/linux-x86/clang-r596125/bin',
        ]
        found = first_existing(candidates)
        if not found:
            raise RuntimeError('Missing clang-r596125 toolchain; pass --llvm or set LLVM_DIR')
        return found

    def _find_android_tree(self, args):
        if args.no_android_update:
            return None
        if args.android_tree:
            return args.android_tree.resolve()
        candidate = self.ws.parent
        target_repo = candidate / 'device/motorola' / f"{self.profile['device']}-kernel"
        if (candidate / 'build/envsetup.sh').is_file() and target_repo.is_dir():
            return candidate
        return None

    def run(self, argv, cwd=None):
        """Log and execute a subprocess cleanly."""
        cmd = [str(x) for x in argv]
        print('+', ' '.join(cmd), flush=True)
        subprocess.run(cmd, cwd=cwd, env=self.env, check=True)

    def make_kernel(self, *targets, **variables):
        """Invoke top-level Kbuild inside kernel-7.3."""
        pahole = str(self.kbt / 'pahole') if self.kbt and (self.kbt / 'pahole').is_file() else 'pahole'
        cmd = [
            'make', '-C', self.kernel, f'O={self.kout}', f'-j{self.args.jobs}',
            'ARCH=arm64', 'LLVM=1', 'LLVM_IAS=1', 'LOCALVERSION=', f'PAHOLE={pahole}',
        ]
        if self.kbt:
            kbt_root = self.kbt.parent
            if (kbt_root / 'include').is_dir():
                cmd.append(f"HOSTCFLAGS=-I{kbt_root / 'include'}")
            if (kbt_root / 'lib64').is_dir():
                kbt_lib = kbt_root / 'lib64'
                cmd.append(f'HOSTLDFLAGS=-Wl,-rpath,{kbt_lib} -L {kbt_lib}')
        cmd += [f'{k}={v}' for k, v in variables.items()]
        self.run([*cmd, *targets])

    def check_dependencies(self):
        """Fail fast on missing tools or source repositories."""
        for tool in ('make', 'bc', 'bison', 'flex', 'perl', 'openssl', 'modinfo', 'mkdtboimg'):
            if not shutil.which(tool, path=self.env['PATH']):
                raise RuntimeError(f'Missing required tool in PATH: {tool}')
        for tool in ('clang', 'ld.lld', 'llvm-ar', 'llvm-nm', 'llvm-strip', 'llvm-objcopy'):
            if not (self.llvm / tool).is_file():
                raise RuntimeError(f'Missing LLVM tool: {self.llvm / tool}')
        if not shutil.which('pahole', path=self.env['PATH']):
            raise RuntimeError('Missing pahole')
        required_dirs = (
            self.kernel, self.vendor, self.dt_kernel,
            self.dt_tech / 'dt-bt', self.dt_tech / 'dt-data',
            self.dt_tech / 'dt-video', self.dt_tech / 'dt-wlan',
            HERE / 'include/linux', self.profile_dir,
        )
        for path in required_dirs:
            if not path.exists():
                raise RuntimeError(f'Missing required directory: {path}')
        if not self.bionic or not (self.bionic / 'libc/kernel/tools/clean_header.py').is_file():
            raise RuntimeError('Missing bionic kernel header tools under tools/bionic or bionic/')
            if not path.exists():
                raise RuntimeError(f'Missing required source directory: {path}')
        if not (self.src / 'tools/gen-qcacld-config.py').is_file():
            raise RuntimeError(f'Missing qcacld generator: {self.src / "tools/gen-qcacld-config.py"}')

    def collect_modules(self, directory):
        """Index built .ko paths from modules.order."""
        order_file = directory / 'modules.order'
        for raw in order_file.read_text().splitlines():
            rel = raw.strip()
            if not rel:
                continue
            ko = Path(rel)
            if not ko.is_absolute():
                ko = directory / ko
            ko = ko.with_suffix('.ko')
            if not ko.is_file():
                raise RuntimeError(f'Built module missing: {ko}')
            self.available[mod_key(ko.name)] = ko

    def build_kernel(self):
        """Configure and compile Linux 7.3 Image, in-tree modules, dtc/fdtoverlay, and sign-file."""
        cfg = self.kernel / 'arch/arm64/configs'
        self.run([
            'bash', self.kernel / 'scripts/kconfig/merge_config.sh', '-m',
            '-O', self.kout, cfg / 'gki_defconfig', cfg / 'fogos_gki.fragment',
        ])
        self.make_kernel('olddefconfig')
        self.make_kernel('Image', 'modules', 'scripts')
        self.collect_modules(self.kout)

    def build_vendor_modules(self):
        """Compile all vendor-6.18 out-of-tree modules against out/kernel."""
        pahole = str(self.kbt / 'pahole') if self.kbt and (self.kbt / 'pahole').is_file() else 'pahole'
        self.run([
            'make', '-C', self.vendor, f'-j{self.args.jobs}',
            f'KERNEL_SRC={self.kernel}',
            f'KERNEL_OUT={self.kout}',
            f'VENDOR_OUT={self.vout}',
            'ARCH=arm64', 'LLVM=1', 'LLVM_IAS=1',
            'CC=clang', 'LD=ld.lld',
            f'PAHOLE={pahole}',
            'LOCALVERSION=',
            'modules',
        ])
        self.collect_modules(self.vout)

    def _compile_dts(self, dts, out_dtb, work_dir):
        pp = work_dir / f'{dts.stem}.pp.dts'
        dt_vendor = self.dt_kernel / 'arch/arm64/boot/dts/vendor'
        dt_qcom = dt_vendor / 'qcom'
        dt_inc = self.dt_kernel / 'include'
        dtc = self.kout / 'scripts/dtc/dtc'
        self.run([
            self.llvm / 'clang', '-E', '-P', '-nostdinc', '-undef', '-D__DTS__',
            '-x', 'assembler-with-cpp',
            '-I', dts.parent, '-I', dt_qcom, '-I', dt_vendor, '-I', dt_inc,
            '-I', self.kernel / 'include', '-I', self.kernel / 'scripts/dtc/include-prefixes',
            '-o', pp, dts,
        ])
        self.run([dtc, '-@', '-q', '-I', 'dts', '-O', 'dtb', '-o', out_dtb, pp])

    def build_dt_and_dtbo(self, dest):
        """Compile and merge base DTB + techpack overlays and create dtbo.img."""
        dt_qcom = self.dt_kernel / 'arch/arm64/boot/dts/vendor/qcom'
        work = self.out / self.board / 'dt'
        if work.exists():
            shutil.rmtree(work)
        work.mkdir(parents=True, exist_ok=True)

        base_dtb = work / 'base.dtb'
        self._compile_dts(dt_qcom / f"blair-moto-{self.profile['device']}-base.dts", base_dtb, work)

        tech_sources = [
            self.dt_tech / 'dt-video/blair-vidc.dts',
            self.dt_tech / 'dt-bt/blair-bt.dts',
            self.dt_tech / 'dt-wlan/blair-cnss.dts',
            self.dt_tech / 'dt-data/blair-ipa.dts',
            dt_qcom / f"blair-{self.profile['device']}-tech-fixups.dts",
        ]
        overlays = []
        for idx, dts in enumerate(tech_sources):
            dtbo = work / f'tech_{idx}.dtbo'
            self._compile_dts(dts, dtbo, work)
            overlays.append(dtbo)

        merged_dtb = dest / 'dtb' / f"blair-moto-{self.profile['device']}-base.dtb"
        fdtoverlay = self.kout / 'scripts/dtc/fdtoverlay'
        self.run([fdtoverlay, '-i', base_dtb, '-o', merged_dtb, *overlays])

        dtbo_bins = []
        for name in self.profile['dtbo']:
            dts = dt_qcom / Path(name).with_suffix('.dts')
            out_dtbo = work / name
            self._compile_dts(dts, out_dtbo, work)
            dtbo_bins.append(out_dtbo)
        self.run(['mkdtboimg', 'create', dest / 'dtbo.img', '--page_size=4096', '--version=0', *dtbo_bins])

    def _module_order(self, roots):
        result, done, visiting = [], set(), set()

        def visit(name):
            k = mod_key(name)
            if k in done:
                return
            if k in visiting:
                raise RuntimeError(f'Module dependency cycle: {k}')
            if k not in self.available:
                raise RuntimeError(f'Required module was not built: {k} ({name})')
            visiting.add(k)
            path = self.available[k]
            deps = subprocess.check_output(['modinfo', '-F', 'depends', str(path)], env=self.env, text=True).strip()
            for dep in filter(None, deps.split(',')):
                visit(dep)
            visiting.remove(k)
            done.add(k)
            result.append(path)

        for root in roots:
            visit(root)
        return result

    def stage_modules(self, dest):
        """Strip and sign required early/vendor modules and copy load/block lists."""
        early = self._module_order(read_names(self.profile_dir / 'modules.load.recovery'))
        vendor = self._module_order(read_names(self.profile_dir / 'modules.load.vendor'))
        blocked = []
        for line in read_names(self.profile_dir / 'modules.blocklist'):
            parts = line.split()
            if len(parts) == 2 and parts[0] == 'blocklist' and mod_key(parts[1]) in self.available:
                blocked.append(parts[1])
        all_mods = self._module_order([p.name for p in early + vendor] + blocked)

        cfg = (self.kout / '.config').read_text()
        sig_algo = re.search(r'^CONFIG_MODULE_SIG_HASH="(\w+)"', cfg, re.M).group(1)
        sign_file = self.kout / 'scripts/sign-file'
        priv_key = self.kout / 'certs/signing_key.pem'
        x509_cert = self.kout / 'certs/signing_key.x509'

        for src in all_mods:
            dst = dest / 'vendor_modules' / src.name
            shutil.copy2(src, dst)
            self.run([self.llvm / 'llvm-strip', '--strip-debug', dst])
            self.run([sign_file, sig_algo, priv_key, x509_cert, dst])

        for src in early:
            shutil.copy2(dest / 'vendor_modules' / src.name, dest / 'modules' / src.name)

        (dest / 'modules.load.recovery').write_text(''.join(p.name + '\n' for p in early))
        (dest / 'modules.load.vendor').write_text(''.join(p.name + '\n' for p in vendor))
        shutil.copy2(self.profile_dir / 'modules.blocklist', dest / 'modules.blocklist')

    def _bionic_clean_tree(self, src_dir, dst_dir, asm_arm64=False):
        """Sanitize UAPI headers with bionic clean_header.py using clang-r596125 libclang."""
        llvm_root = self.llvm.parent
        py_site = llvm_root / 'lib/python3/site-packages'
        libclang = next((p for p in (llvm_root / 'lib/libclang.so', llvm_root / 'musl/lib/libclang.so') if p.is_file()), None)
        if not py_site.is_dir() or not libclang:
            raise RuntimeError(f'Missing libclang/python bindings under {llvm_root}')

        bionic_env = self.out / 'bionic-env'
        bionic_link = bionic_env / 'bionic'
        bionic_env.mkdir(parents=True, exist_ok=True)
        if bionic_link.is_symlink() or bionic_link.exists():
            bionic_link.unlink()
        bionic_link.symlink_to(self.bionic)

        clang_lib = bionic_env / 'prebuilts/clang/host/linux-x86/clang-stable/lib'
        clang_lib.mkdir(parents=True, exist_ok=True)
        clang_link = clang_lib / 'libclang.so'
        if clang_link.is_symlink() or clang_link.exists():
            clang_link.unlink()
        clang_link.symlink_to(libclang)

        if str(py_site) not in sys.path:
            sys.path.insert(0, str(py_site))
        tools_dir = str(self.bionic / 'libc/kernel/tools')
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)

        from clang.cindex import Cursor, conf
        os.environ['ANDROID_BUILD_TOP'] = str(bionic_env)
        if not hasattr(Cursor, 'is_null'):
            Cursor.is_null = lambda c: c == conf.lib.clang_getNullCursor()
        from clean_header import cleanupFile, kernel_structs_to_remove
        kernel_structs_to_remove['sched_param'] = None

        prev_cwd = Path.cwd()
        os.chdir(bionic_env)
        try:
            for hdr in sorted(src_dir.rglob('*.h')):
                rel = hdr.relative_to(src_dir)
                cleaner = ('asm-arm64/' + str(rel)[4:]) if (asm_arm64 and str(rel).startswith('asm/')) else str(rel)
                cleaned = cleanupFile(str(dst_dir / rel), str(hdr), cleaner)
                if cleaned is None:
                    raise RuntimeError(f'clean_header failed on {hdr}')
                target = dst_dir / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(cleaned)
        finally:
            os.chdir(prev_cwd)

    def stage_headers(self, dest):
        """Export mainline + vendor UAPI headers cleanly and pack kernel-uapi-headers.tar.gz."""
        hdr_out = self.out / 'headers-install'
        if hdr_out.exists():
            shutil.rmtree(hdr_out)
        self.make_kernel('headers_install', INSTALL_HDR_PATH=hdr_out)

        headers = dest / 'kernel-headers'
        shutil.copytree(hdr_out / 'include', headers)
        self._bionic_clean_tree(hdr_out / 'include', headers, asm_arm64=True)

        audio_uapi = self.vendor / 'techpack/audio/include/uapi/audio'
        if audio_uapi.is_dir():
            shutil.copytree(audio_uapi, headers, dirs_exist_ok=True)
            self._bionic_clean_tree(audio_uapi, headers, asm_arm64=False)

        for rel_dir in VENDOR_UAPI_DIRS:
            uapi_src = self.vendor / rel_dir
            if uapi_src.is_dir():
                shutil.copytree(uapi_src, headers, dirs_exist_ok=True)

        rmnet = HERE / 'include/linux/rmnet_data.h'
        rmnet_dst = headers / 'linux/rmnet_data.h'
        rmnet_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(rmnet, rmnet_dst)

        msm_audio = headers / 'linux/msm_audio.h'
        msm_audio_text = msm_audio.read_text()
        if 'IOCTL_MAP_PHYS_ADDR' not in msm_audio_text:
            msm_audio.write_text(
                msm_audio_text.rstrip() + '\n\n'
                '#ifndef IOCTL_MAP_PHYS_ADDR\n'
                '#define IOCTL_MAP_PHYS_ADDR _IOW(AUDIO_IOCTL_MAGIC, 97, int)\n'
                '#define IOCTL_UNMAP_PHYS_ADDR _IOW(AUDIO_IOCTL_MAGIC, 98, int)\n'
                '#endif\n'
            )

        ver = {}
        for line in (self.kernel / 'Makefile').read_text().splitlines():
            if ' = ' in line:
                k, v = line.split(' = ', 1)
                if k in ('VERSION', 'PATCHLEVEL', 'SUBLEVEL'):
                    ver[k] = v.strip()
        (headers / 'Makefile').write_text(
            ''.join(f'{k} = {ver[k]}\n' for k in ('VERSION', 'PATCHLEVEL', 'SUBLEVEL'))
        )
        (headers / 'Kbuild').write_text(
            '# SPDX-License-Identifier: GPL-2.0-only WITH Linux-syscall-note\n'
            'header-y += display/\n'
        )
        cfg_dir = headers / 'arch/arm64/configs'
        cfg_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.kout / '.config', cfg_dir / 'fogos_prebuilt_defconfig')

        with tarfile.open(dest / 'kernel-uapi-headers.tar.gz', 'w:gz') as archive:
            archive.add(headers, arcname='usr/include')

    def stage_all(self):
        """Assemble prebuilt directory atomically and sync to Android fogos-kernel repo."""
        dest = self.prebuilt.with_name(f'{self.prebuilt.name}.building')
        if dest.exists():
            shutil.rmtree(dest)
        for sub in ('dtb', 'modules', 'vendor_modules'):
            (dest / sub).mkdir(parents=True, exist_ok=True)

        shutil.copy2(self.kout / 'arch/arm64/boot/Image', dest / 'Image')
        self.stage_modules(dest)
        self.build_dt_and_dtbo(dest)
        self.stage_headers(dest)

        if self.prebuilt.exists():
            backup = self.prebuilt.with_name(f'{self.prebuilt.name}.previous')
            if backup.exists():
                shutil.rmtree(backup)
            self.prebuilt.rename(backup)
        dest.rename(self.prebuilt)
        print(f'PREBUILT STAGED: {self.prebuilt}', flush=True)

        if self.android_tree:
            target = self.android_tree / 'device/motorola' / f"{self.profile['device']}-kernel" / VERSION
            if target.is_symlink():
                raise RuntimeError(f'Android target is a symlink: {target}')
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp_target = target.with_name(f'.{VERSION}.updating')
            if tmp_target.exists():
                shutil.rmtree(tmp_target)
            shutil.copytree(self.prebuilt, tmp_target)
            if target.exists():
                shutil.rmtree(target)
            tmp_target.rename(target)
            print(f'ANDROID PREBUILT UPDATED: {target}', flush=True)

    def execute(self):
        """Run full build and prebuilt update under workspace lock."""
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / 'tmp').mkdir(exist_ok=True)
        with (self.out / '.build.lock').open('w') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError('Another kernel build is running in this workspace') from None
            self.check_dependencies()
            self.kout.mkdir(parents=True, exist_ok=True)
            self.vout.mkdir(parents=True, exist_ok=True)
            self.build_kernel()
            self.build_vendor_modules()
            self.stage_all()
        release = (self.kout / 'include/config/kernel.release').read_text().strip()
        print(f'BUILD COMPLETE: {release}', flush=True)


def main():
    """CLI entrypoint."""
    args = parse_args()
    builder = Builder(args)
    if args.plan:
        android_target = (
            str(builder.android_tree / 'device/motorola' / f"{builder.profile['device']}-kernel" / VERSION)
            if builder.android_tree else None
        )
        print(json.dumps({
            'board': builder.board,
            'version': VERSION,
            'jobs': args.jobs,
            'llvm': str(builder.llvm),
            'kbt': str(builder.kbt) if builder.kbt else None,
            'kernel_src': str(builder.kernel),
            'vendor_src': str(builder.vendor),
            'dt_src': str(builder.dt_kernel),
            'prebuilt': str(builder.prebuilt),
            'android_target': android_target,
            'steps': [
                'configure and build kernel-7.3 (gki_defconfig + fogos_gki.fragment)',
                'build vendor-6.18 external modules',
                'strip and sign early/vendor modules cleanly',
                'compile and merge base DTB + techpack overlays and dtbo.img',
                'export mainline + vendor UAPI headers and kernel-uapi-headers.tar.gz',
                'stage prebuilt/FOGOS/7.3 and auto-update device/motorola/fogos-kernel/7.3',
            ],
        }, indent=2))
        return
    try:
        builder.execute()
    except (RuntimeError, subprocess.CalledProcessError) as exc:
        print(f'BUILD FAILED: {exc}', file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == '__main__':
    main()
