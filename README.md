# Motorola SM6375 (fogos) Linux 7.3 Kernel Builder

Builds `Image`, signed out-of-tree `vendor-6.18` kernel modules, merged `dtb`, `dtbo.img`, load lists, and UAPI headers for **Linux 7.3 (`7.3.0-Benihime|紅姫`)**, stages the prebuilt tree at `prebuilt/FOGOS/7.3`, and automatically updates `device/motorola/fogos-kernel/7.3` when run inside an Android tree workspace.

## Usage

```sh
./src/kernel_build/build.sh FOGOS
```

Common options:

```sh
./src/kernel_build/build.sh FOGOS --plan
./src/kernel_build/build.sh FOGOS --jobs 32
./src/kernel_build/build.sh FOGOS --no-android-update
./src/kernel_build/build.sh FOGOS --android-tree /path/to/aosp
```

Toolchain paths are auto-detected from `prebuilts/clang/clang-r596125/bin` (or `../prebuilts/clang/host/linux-x86/clang-r596125/bin`) and `prebuilts/kernel-build-tools/linux-x86/bin`, with `--llvm` / `LLVM_DIR` overrides supported.
