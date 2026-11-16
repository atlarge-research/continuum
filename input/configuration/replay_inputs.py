"""Fixed trace identities from the selected modified Mahimahi source, without trace binaries."""

from types import MappingProxyType

from .resolved_experiment import TraceFile, TracePair


MAHIMAHI_REPOSITORY = 'https://github.com/atlarge-research/continuum-modded-mahimahi.git'
MAHIMAHI_REVISION = '42c0e016778e1ad61617b33a7c6758e575599b5d'
# Preserve upstream COPYING (GPLv3) and traces/README's Saturator/NSDI2013 attribution
# through acquisition. Paths below name installed guest assets, not coordinator inputs.
_PINS = {
    '4g_us_verizon_mahimahi': (
        'Verizon-LTE-driving',
        '669840f626966d7490a27629d4227eb2a866d40f104a6217c53b3f4b5a207d1f',
        '79f1860b7b195496d7d388d090edb3eaa9cecbbdfb489bf4a5a73d95d8c2e7ce'),
    'lte_nl_kpn_mahimahi': (
        'KPN_4G', '65dcdd52a5fd1f4710c8138fa1422b5dd4fa0dd97a74774c860ad7461c331c46',
        '7d3723265e86b2eaf3a9d3b51a0beece842d84d4df7e1bf25bb675b2f62c6a5e'),
    '5g_nl_kpn_mahimahi': (
        'KPN_5G', '2ef493f43d57443c6846cbee871c0d2a6dcff1dd72ced249997894289a04fd13',
        'ae9caa1e6d77614fd43fb774356092b9d96ba8b8b9b3df5c7eb398c5260ec228'),
    '5g_obstacled_nl_kpn_mahimahi': (
        'KPN_5G_low_band',
        'b055fb26b31049bdd4d8fb5154d5522e8fc7e308490929afb3f721c5f7860bd3',
        'c7f294b8a58fa81476fa14cd2bb9fec62cabc89bc7e13420153699f0a85749ac'),
    'evdo_us_verizon_mahimahi': (
        'Verizon-EVDO-driving',
        '6055d60d234030035f59475dc1d39d99e7c2817b9fa5d485f1f0710b1aae2075',
        '60c9cd7b5d8be7d89d3807052a043f54787958f04cfd4c6c16fcdac6e2c3b9da'),
}
BUILTIN_TRACE_PAIRS = MappingProxyType({
    preset: TracePair(
        TraceFile(f'/home/mahimahi/traces/{stem}.up', 'sha256:'+up),
        TraceFile(f'/home/mahimahi/traces/{stem}.down', 'sha256:'+down),
    ) for preset, (stem, up, down) in _PINS.items()
})
