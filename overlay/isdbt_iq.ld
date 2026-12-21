/* SPDX-License-Identifier: Apache-2.0 OR MIT */
stock_start = 0x445f0;
stock_ts_header = 0x425c8;
stock_version = 0x505e4;
stock_reply = 0x509c6;
stock_diag = 0x4f4c0;
set_clock = 0x46068;
pll_set = 0x10d0;
frontend_mode = 0x4c564;
get_clock = 0x4dbf8;
stock_done = 0x47194;
stock_demod_continue = 0x4915a;
stock_demod_exit = 0x491b6;
stock_tick_check = 0x4367e;
stock_lock_check = 0x50d54;
stock_recalibrate = 0x50d62;
stock_pll_program = 0x50da0;
stock_trim_table = 0x440c8;
stock_fast_retune = 0x40dac;
stock_set_pga = 0x451d4;
stock_set_lna = 0x451a8;
stock_set_vhf_coupling = 0x453c8;
stock_lna_table = 0xf6cea8;
stock_mixer_table = 0x53470;
stock_masked_write = 0x454ac;
stock_merge_fields = 0x454b0;
stock_pll_shift = 0x49390;
full_vco_table = state + 0xfc;
irq_lock = 0xb64;
irq_unlock = 0xb94;
msg_submit = 0x9260;
descs = state + 0x100;
descs_end = descs + 3*32;
SECTIONS {
    .entry 0x40262 : AT(0) { *(.entry) }
    .ts 0x425c2 : AT(8) { *(.ts) }
    .callback 0x42692 : AT(14) { *(.callback) }
    .diag 0x487f2 : AT(20) { *(.diag) }
    .resize 0x4312c : AT(28) { *(.resize) }
    .demod 0x49156 : AT(32) { *(.demod) }
    .version 0x50250 : AT(36) { *(.version) }
    .demod_tick 0x4367a : AT(40) { *(.demod_tick) }
    .rf_tune 0x50d4e : AT(44) { *(.rf_tune) }
    .rf_trim 0x440c4 : AT(50) { *(.rf_trim) }
    .rf_write 0x454ac : AT(54) { *(.rf_write) }
    .shift 0x4da9c : AT(58) { *(.shift) }
    .probe 0x551a4 : AT(66) { *(.probe) }
    ASSERT(SIZEOF(.entry)==8 && SIZEOF(.ts)==6 && SIZEOF(.callback)==6
        && SIZEOF(.diag)==8 && SIZEOF(.resize)==4 && SIZEOF(.demod)==4
        && SIZEOF(.version)==4 && SIZEOF(.demod_tick)==4
        && SIZEOF(.rf_tune)==6 && SIZEOF(.rf_trim)==4 && SIZEOF(.rf_write)==4
        && SIZEOF(.shift)==8, "wrong hook width")
    ASSERT(profile_fir4_ring_end <= profile_fir4_slots_start, "low-rate DMA/TX overlap")
    ASSERT(profile_raw12_ring_end <= dccm+8192 && profile_raw14_ring_end <= dccm+8192,
           "wideband DMA outside borrowed pages")
    ASSERT(profile_raw12_slots_start >= backup+8192 && profile_raw14_slots_start >= backup+8192,
           "wideband TX overwrites backup")
    ASSERT(profile_fir4_slots_end <= state &&
           profile_raw12_slots_end <= state && profile_raw14_slots_end <= state, "TX overwrites state")
    ASSERT(. <= loan_backup, "overlay overlaps DCCM save area")
    ASSERT(loan_backup == 0x58000 && loan_backup + 8192 == 0x5a000, "DCCM save extent")
    ASSERT(backup >= 0xe50eb0 && backup+8192 == 0xe53000, "TS/backup overlap")
    ASSERT(dccm == 0xf68704 && dccm+8192 == 0xf6a704, "diagnostic pages")
    ASSERT(profile_full12_ring_end <= dccm+8192 && profile_full12_slots_start >= backup+8192 &&
           profile_full12_slots_end <= state, "full12 DMA/TX outside reserved memory")
    ASSERT(profile_full2p4_ring_end <= dccm+8192 && profile_full2p4_slots_start >= backup+8192 &&
           profile_full2p4_slots_end <= state, "full2p4 DMA/TX outside reserved memory")
    ASSERT(profile_full1p05_ring_end <= dccm+8192 && profile_full1p05_slots_start >= backup+8192 &&
           profile_full1p05_slots_end <= state, "full1p05 DMA/TX outside reserved memory")
    ASSERT(profile_raw16_ring_end <= dccm+8192 && profile_raw16_slots_start >= backup+8192 &&
           profile_raw16_slots_end <= state, "raw16 DMA/TX outside reserved memory")
    ASSERT(profile_raw19_ring_end <= dccm+8192 && profile_raw19_slots_start == backup &&
           profile_raw19_slots_end <= state, "raw19 DMA/TX outside reserved memory")
    ASSERT(profile_raw20_words == profile_raw19_words && profile_raw20_ring_end <= dccm+8192 &&
           profile_raw20_slots_start == backup && profile_raw20_slots_end <= state, "raw20 DMA/TX geometry")
    ASSERT(profile_full13_words == profile_raw20_words && profile_full13_ring_end <= dccm+8192 &&
           profile_full13_slots_start == backup && profile_full13_slots_end <= state, "full13 DMA/TX geometry")
    ASSERT(state == 0xe6be00 && descs_end <= 0xe6c000, "control extent")
}
