# SPDX-License-Identifier: Apache-2.0 OR MIT
project(
  'pxs1ud-sdr',
  'c',
  version: '0.7.0',
  license: 'Apache-2.0 OR MIT',
  license_files: ['LICENSE-APACHE', 'LICENSE-MIT'],
  meson_version: '>=1.3.0',
  default_options: [
    'c_std=c11',
    'buildtype=release',
    'warning_level=2',
  ],
)

fs = import('fs')
py = import('python').find_installation('python3')
cc = meson.get_compiler('c')

m_dep = cc.find_library('m', required: false)
dl_dep = cc.find_library('dl', required: false)
threads_dep = dependency('threads', required: get_option('isdbc'))
usb_dep = dependency('libusb-1.0', required: get_option('usb'))

specan_opt = get_option('specan')
has_numpy = run_command(py, '-c', 'import numpy', check: false).returncode() == 0
if specan_opt.enabled()
  specan_enabled = true
elif specan_opt.auto()
  specan_enabled = has_numpy
  if not has_numpy
    message('Skipping pxs1ud-specan: python3 numpy module not found (pass -Dspecan=enabled to install anyway)')
  endif
else
  specan_enabled = false
endif

cpu_args = []
has_arch_arg = false
foreach arg : get_option('c_args')
  if arg.startswith('-march=') or arg.startswith('-mcpu=')
    has_arch_arg = true
  endif
endforeach

native_opt = get_option('native_cpu')
if native_opt.enabled()
  cpu_args = cc.get_supported_arguments('-march=native')
  if cpu_args.length() == 0
    error('-Dnative_cpu=enabled requested, but C compiler does not support -march=native')
  endif
elif native_opt.auto() and not meson.is_cross_build() and not has_arch_arg
  cpu_args = cc.get_supported_arguments('-march=native')
endif

bindir = get_option('bindir')
pkglibdir = get_option('libdir') / 'pxs1ud-sdr'
pkgdatadir = get_option('datadir') / 'pxs1ud-sdr'
pkgmoddir = pkgdatadir / 'pxs1ud_sdr'

rel_datadir_from_bindir = fs.relative_to(pkgdatadir, bindir)
rel_libdir_from_pkgmoddir = fs.relative_to(pkglibdir, pkgmoddir)

qam_lib = shared_library(
  'pxs1ud_qam',
  ['src/isdbc_native.c', 'src/iq_unpack.c', 'src/iq_spur.c'],
  c_args: cpu_args,
  dependencies: [m_dep],
  install: true,
  install_dir: pkglibdir,
)

build_deps = [qam_lib]
if usb_dep.found()
  usb_lib = shared_library(
    'pxs1ud_usb',
    'src/isdbc_native.c',
    c_args: cpu_args + ['-DBUILD_USB'],
    dependencies: [usb_dep, m_dep],
    install: true,
    install_dir: pkglibdir,
  )
  build_deps += [usb_lib]
  usb_fixture = shared_module(
    'usb_fixture', 'tests/usb_fixture.c',
    c_args: ['-DBUILD_USB'], dependencies: [usb_dep],
    build_by_default: false,
  )
endif

isdbc_exe = disabler()
if get_option('isdbc')
  demod_fp_args = cc.get_supported_arguments(
    '-fno-math-errno',
    '-fno-trapping-math',
    '-fno-signed-zeros',
    '-fassociative-math',
  )
  qam_core = static_library(
    'pxs1ud_qam_core',
    ['src/isdbc_native.c', 'src/iq_unpack.c', 'src/iq_spur.c'],
    c_args: cpu_args,
    install: false,
  )
  isdbc_profiles = custom_target(
    'isdbc-profiles', output: 'isdbc_profiles.inc', input: 'src/isdbc_profiles.py',
    command: [py, '@INPUT@'], capture: true, depend_files: files('pxs1ud_sdr/profiles.py'),
    env: {'PYTHONPATH': meson.project_source_root(), 'PYTHONDONTWRITEBYTECODE': '1'},
  )
  isdbc_exe = executable(
    'pxs1ud-isdbc',
    ['src/pxs1ud_isdbc.c', 'src/native_wire.c', isdbc_profiles],
    c_args: cpu_args + demod_fp_args,
    link_with: qam_core,
    dependencies: [m_dep, threads_dep, dl_dep],
    install: true,
    install_dir: bindir,
  )
  fs.copyfile('mirakc/mirakc-bs-tune.sh', 'pxs1ud-isdbc-bs')
  install_data(
    'mirakc/mirakc-bs-tune.sh',
    rename: 'pxs1ud-isdbc-bs',
    install_dir: bindir,
    install_mode: 'rwxr-xr-x',
  )
  install_data('mirakc/mirakc-bs-config.yml', install_dir: pkgdatadir)
  build_deps += [isdbc_exe]
endif

overlay_bin = custom_target(
  'isdbt-iq-overlay',
  input: ['overlay/isdbt_iq.S', 'overlay/isdbt_iq.ld'],
  output: 'isdbt_iq.bin',
  command: [py, files('overlay/arc_overlay.py'), '@INPUT0@', '@INPUT1@', '-o', '@OUTPUT@'],
  depend_files: files('overlay/arc_overlay.py', 'pxs1ud_sdr/firmware.py', 'pxs1ud_sdr/profiles.py'),
  env: {
    'PYTHONPATH': meson.project_source_root(),
    'PYTHONDONTWRITEBYTECODE': '1',
  },
  install: true,
  install_dir: pkgdatadir,
)
build_deps += [overlay_bin]

py_sources = [
  'pxs1ud_sdr/__init__.py',
  'pxs1ud_sdr/iq.py',
  'pxs1ud_sdr/firmware.py',
  'pxs1ud_sdr/profiles.py',
  'pxs1ud_sdr/rates.py',
  'pxs1ud_sdr/probe.py',
  'pxs1ud_sdr/wire.py',
]
if usb_dep.found()
  py_sources += ['pxs1ud_sdr/rtl_tcp.py']
endif
if specan_enabled
  install_subdir('pxs1ud_sdr/scan', install_dir: pkgmoddir, exclude_directories: ['__pycache__'])
  subdir('web')
  build_deps += web_assets
  py_sources += [
    'pxs1ud_sdr/demod.py',
    'pxs1ud_sdr/rf.py',
    'pxs1ud_sdr/receiver.py',
    'pxs1ud_sdr/soapy.py',
    'pxs1ud_sdr/soapy_rx.py',
    'pxs1ud_sdr/spectrum.py',
    'pxs1ud_sdr/specan.py',
  ]
endif

install_data(
  py_sources,
  install_dir: pkgmoddir,
)

configure_file(
  input: 'pxs1ud_sdr/_layout.py.in',
  output: '_layout.py',
  configuration: {'REL_LIBDIR_FROM_PKGMODDIR': rel_libdir_from_pkgmoddir},
  install: true,
  install_dir: pkgmoddir,
)

entrypoints = {
  'pxs1ud-iq': 'probe',
}
if specan_enabled
  entrypoints += {
    'pxs1ud-scan': 'scan.cli',
    'pxs1ud-specan': 'specan',
  }
endif
if usb_dep.found()
  entrypoints += {'pxs1ud-rtl-tcp': 'rtl_tcp'}
endif

foreach cli_name, mod_name : entrypoints
  configure_file(
    input: 'pxs1ud_sdr/launcher.py.in',
    output: cli_name,
    configuration: {
      'REL_DATADIR_FROM_BINDIR': rel_datadir_from_bindir,
      'MODULE': mod_name,
    },
    install: true,
    install_dir: bindir,
    install_mode: 'rwxr-xr-x',
  )
endforeach

devenv = environment()
soapy_opt = get_option('soapysdr')
soapy_dep = dependency('SoapySDR', version: '>=0.8', method: 'pkg-config', required: soapy_opt)
if soapy_dep.found() and add_languages('cpp', native: false, required: soapy_opt)
  soapy_client_lib = shared_library(
    'pxs1ud_soapy',
    ['src/soapy/client.cpp'],
    dependencies: [soapy_dep],
    override_options: ['cpp_std=c++17'],
    gnu_symbol_visibility: 'hidden',
    install: true,
    install_dir: pkglibdir,
  )
  build_deps += [soapy_client_lib]
  subdir('src/soapy')
endif
devenv.prepend('PYTHONPATH', meson.project_source_root())
devenv.prepend('PATH', meson.current_build_dir())
devenv.set('PXS1UD_SDR_LIBDIR', meson.current_build_dir())
devenv.set('PXS1UD_SDR_DATADIR', meson.current_build_dir())
devenv.set('PYTHONDONTWRITEBYTECODE', '1')
meson.add_devenv(devenv)

test_env = {
  'PYTHONPATH': meson.project_source_root(),
  'PXS1UD_SDR_LIBDIR': meson.current_build_dir(),
  'PXS1UD_SDR_DATADIR': meson.current_build_dir(),
  'PYTHONDONTWRITEBYTECODE': '1',
}

host_args = [files('tests/verify_isdbt_iq.py'), '--suite', 'host', '--work', meson.current_build_dir()]
if usb_dep.found()
  host_args += ['--usb-fixture', usb_fixture]
endif
if get_option('isdbc')
  host_args += ['--isdbc', isdbc_exe.full_path()]
endif

test(
  'host',
  py,
  args: host_args,
  depends: build_deps,
  env: test_env,
  suite: 'host',
  timeout: 120,
)

fw_stock = get_option('firmware_stock')
if fw_stock != ''
  fw_args = [
    files('tests/verify_isdbt_iq.py'),
    '--suite', 'firmware',
    '--stock', fw_stock,
    '--tool-prefix', get_option('arc_tool_prefix'),
    '--work', meson.current_build_dir(),
  ]
  if get_option('ghidra_processor') != ''
    fw_args += ['--processor', get_option('ghidra_processor')]
  endif
  test(
    'firmware',
    py,
    args: fw_args,
    depends: build_deps,
    env: test_env,
    suite: 'firmware',
    timeout: 600,
  )
endif
