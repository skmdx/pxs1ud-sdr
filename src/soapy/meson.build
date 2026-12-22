# SPDX-License-Identifier: Apache-2.0 OR MIT
cpp = meson.get_compiler('cpp')
abi = cpp.get_define('SOAPY_SDR_ABI_VERSION', prefix: '#include <SoapySDR/Version.h>', dependencies: soapy_dep).strip('"')
module_dir = soapy_dep.get_variable(pkgconfig: 'modulesdir', default_value: '')
if module_dir == ''
  module_dir = get_option('libdir') / 'SoapySDR' / ('modules' + abi)
elif fs.is_absolute(module_dir)
  module_dir = fs.relative_to(module_dir, soapy_dep.get_variable(pkgconfig: 'prefix'))
endif

profiles = custom_target(
  'soapy-profiles', output: 'profiles.inc', input: 'profiles.py',
  command: [py, '@INPUT@'], capture: true, depend_files: files('../../pxs1ud_sdr/iq.py', '../../pxs1ud_sdr/profiles.py', '../../pxs1ud_sdr/rates.py'),
  env: {'PYTHONPATH': meson.project_source_root(), 'PYTHONDONTWRITEBYTECODE': '1'},
)
soapy_module = shared_module(
  'pxs1udSupport', ['device.cpp', 'stream.cpp', '../native_wire.c', '../iq_unpack.c', '../iq_spur.c', profiles],
  include_directories: include_directories('..'), c_args: cpu_args,
  dependencies: [soapy_dep, m_dep, dependency('threads')], override_options: ['cpp_std=c++17'],
  gnu_symbol_visibility: 'hidden', install: true, install_dir: module_dir,
)
devenv.prepend('SOAPY_SDR_PLUGIN_PATH', meson.current_build_dir())
soapy_client = executable('soapy-test-client', '../../tests/soapy_client.cpp',
  dependencies: soapy_dep, override_options: ['cpp_std=c++17'], install: false)
test('soapy', py, args: [files('../../tests/soapy_host.py'), soapy_client],
  depends: soapy_module, suite: 'host', timeout: 90,
  env: {'SOAPY_SDR_ROOT': meson.current_build_dir(), 'SOAPY_SDR_PLUGIN_PATH': meson.current_build_dir(),
        'PYTHONPATH': meson.project_source_root(), 'PYTHONDONTWRITEBYTECODE': '1'})
if specan_enabled
  test('soapy-specan', py, args: [files('../../tests/soapy_specan.py')],
    depends: [soapy_module, soapy_client_lib, qam_lib, web_assets], suite: 'host', timeout: 90,
    env: {'SOAPY_SDR_ROOT': meson.current_build_dir(), 'SOAPY_SDR_PLUGIN_PATH': meson.current_build_dir(),
          'PXS1UD_SDR_LIBDIR': meson.project_build_root(), 'PXS1UD_SDR_DATADIR': meson.project_build_root(),
          'PYTHONPATH': meson.project_source_root(), 'PYTHONDONTWRITEBYTECODE': '1'})
endif
