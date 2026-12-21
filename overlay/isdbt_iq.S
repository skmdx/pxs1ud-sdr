/* SPDX-License-Identifier: Apache-2.0 OR MIT */
    .cpu arc700
    .equ dma, 0x856000
    .equ mux, 0x840280
    .equ tap, 0x8403b0
    .equ timer, 0x880040
    .equ done, 0x400
    .equ vco_high_start, 313000000
    .equ stream_tag, 0x34535142
    .equ clock_tag, 0x31545142
    .equ rfclock_tag, 0x31435142
    .equ retune_tag, 0x31525142
    .equ filter_tag, 0x31465142
    .equ block_tag, 0x34425149
    /* Request/terminal offsets include the eight-byte Siano header. */
    .equ gains,28              /* low to high bytes: PGA, LNA, mixer, LPF */
    .equ rf_gain,0x852000
    .equ rf04,0x852004
    .equ rf2c,0x85202c
    .equ rf40,0x852040
    .equ stock_lpf_ram,0xf6cddc
    .equ status,32
    .equ stage,36
    .equ packed_count,40
    .equ submitted,48
    .equ frames,56
    .equ completions,64
    .equ elapsed,72
    .equ first_ready,80
    .equ pack_min,84
    .equ pack_max,88
    .equ pack_sum,92
    .equ cursor,100
    .equ producer,104
    .equ sysclk,112
    .equ pll2_m,116
    .equ saved_gain,96
    .equ hold_banks,100
    .equ saved_irq,104
    .equ hold_extension,29
    .equ gain_mask,112
    .equ rf40_mask,116
    .equ saved_rf40,120
    .equ rf04_mask,124
    .equ saved_rf04,128
    .equ saved_pll2,132
    .equ clock_generation,136
    .equ tune_generation,0xf6b25c
    .equ pll2,0x900004
    .equ pll_gate,0x90001c
    .section .entry,"ax"
    jl start
    .section .ts,"ax"
    b ts_geometry
    nop_s
    .section .callback,"ax"
    mov_s r0, tx_done
    .section .diag,"ax"
    jl diag_gate
    .section .resize,"ax"
    b fixed_ts_size
    .section .demod,"ax"
    b demod_guard
    .section .version,"ax"
    beq select_503
    .section .demod_tick,"ax"
    b demod_tick
    .section .rf_tune,"ax"
    b select_vco_table
    nop_s
    .section .rf_trim,"ax"
    b trim_vco_table
    .section .rf_write,"ax"
    b guard_gain_write
    .section .shift,"ax"
    jl tune_pll

    .section .probe,"ax"
start:
    mov_s r0, 0
    st r0,[state]
    st r0,[state+4]
    st r0,[state+gain_mask]
    st r0,[state+rf40_mask]
    st r0,[state+rf04_mask]
    st r0,[state+saved_pll2]
    st r0,[state+clock_generation]
    st r0,[full_vco_table]
    mov r1,descs+28
    mov_s r2,3
clear_slots:
    st.ab r0,[r1,32]
    sub.f r2,r2,1
    bnz clear_slots
    b stock_start
ts_geometry:
    mov_s r0,0xf6851c
    mov_s r1,2
    st_s r1,[r0]
    mov_s r1,1880
    st_s r1,[r0,4]
    mov_s r0,0xf6ae38
    b stock_ts_header
fixed_ts_size:
    cmp r0,1880
    mov_s r0,0
    mov.ne r0,-1
    j_s [blink]

/* The stock transport invokes r1=original descriptor on completion. */
tx_done:
    sub r3,r1,descs
    cmp r3,96
    bhs stock_done
    tst r3,31
    bne stock_done
    ld r3,[r1,28]
    brne r3,1,release_slot
    ld r3,[state+44]
    add.f r3,r3,1
    st r3,[state+44]
    ld r3,[state+40]
    adc r3,r3,0
    st r3,[state+40]
release_slot:
    mov_s r3,0
    st r3,[r1,28]
    j_s [blink]
/* Serialize stock diagnostic processing and capture. The stock caller
   retries on zero. The claim remains held across the entire stock call. */
diag_gate:
    push_s blink
    .irp R,r0,r1,r2,r3
    push \R
    .endr
    bl irq_lock
    ld r1,[state]
    ld r2,[state+4]
    or.f r1,r1,r2
    bnz diag_busy
    mov r1,1
    st r1,[state+4]
    bl irq_unlock
    .irp R,r3,r2,r1,r0
    pop \R
    .endr
    bl stock_diag
    push_s r0
    bl irq_lock
    mov r1,0
    st r1,[state+4]
    bl irq_unlock
    pop_s r0
    pop_s blink
    j_s [blink]
diag_busy:
    bl irq_unlock
    add sp,sp,16
    mov_s r0,0
    pop_s blink
    j_s [blink]
demod_guard:
    ld r0,[state]
    cmp r0,0
    bne stock_demod_exit
    ldw.x r0,[r14]
    cmp r0,99
    b stock_demod_continue

/* The stock periodic ISDB-T worker treats state 2 as idle and 1 as a stop
   handshake. During capture take its idle path only from state 0. */
demod_tick:
    ld r0,[state]
    cmp r0,0
    ld.di r0,[r1]
    beq stock_tick_check
    cmp r0,0
    mov.eq r0,2
    b stock_tick_check

select_503:
    brlo r13,12,version
    ld_s r0,[r14,8]
    breq r0,clock_tag,clock
    breq r0,rfclock_tag,rfclock
    cmp r0,filter_tag
    beq filter
    cmp r0,retune_tag
    beq retune
    brne r0,stream_tag,version
    cmp r13,120
    bne version
    bl stream
    b stock_reply

clock:
    brne r13,16,version
    ld.di r0,[timer]
    st_s r0,[r14,12]
    b stock_reply
/* A repeated frequency can still show the previous RF lock. Request 776
   increments tune_generation at 0x428b2, even on a same-frequency tune. */
rfclock:
    brne r13,16,version
    ld r1,[tune_generation]
    ld r2,[state+clock_generation]
    bl read_pll2_m
    cmp r1,r2
    mov.ne r0,-1
    st_s r0,[r14,12]
    b stock_reply
version:
    b stock_version

/* 0x49438 reloads the default row. When both shifts are unchanged,
   0x49704 skips the PLL update and the M2 store at 0x49728. Synchronize
   the row before 0x4a9ec uses it, then publish this tune's generation. */
tune_pll:
    push_s blink
    ld r1,[tune_generation]
    push_s r1
    bl stock_pll_shift
    bl read_pll2_m
    stw r0,[0xf6ccb8]
    pop_s r1
    st r1,[state+clock_generation]
    pop_s blink
    j_s [blink]
    .balign 4
read_pll2_m:
    ld.di r0,[pll2]
    lsr r0,r0,8
    and r0,r0,0x3ff
    j_s [blink]

/* Pre-apply or restore the ultra-narrow analog LPF (rf40[30] + rf04[5:3])
   while idle so stock periodic AGC settles against the narrowband signal
   before BQS4 starts DMA. Code 0 restores wideband; 8..11 enable narrowband. */
filter:
    cmp r13,16
    bne version
    bl irq_lock
    push_s r0
    ld r1,[state]
    ld r2,[state+4]
    or.f r1,r1,r2
    bnz filter_busy
    ld_s r3,[r14,12]
    breq r3,0,filter_restore
    sub r2,r3,8
    cmp r2,3
    bhi filter_invalid
    mov r1,narrow_lpf_codes
    ldb r2,[r1,r2]
    asl r2,r2,3
    mov r1,0x38
    mov r0,rf04
    bl stock_masked_write
    mov r0,rf40
    mov r1,0x40000000
    mov r2,0
    bl stock_masked_write
    mov_s r1,0
    b filter_reply
filter_restore:
    ld r2,[stock_lpf_ram]
    and r2,r2,7
    asl r2,r2,3
    mov r1,0x38
    mov r0,rf04
    bl stock_masked_write
    mov r0,rf40
    mov r1,0x40000000
    mov r2,0x40000000
    bl stock_masked_write
    mov_s r1,0
    b filter_reply
filter_busy:
    mov_s r1,2
    b filter_reply
filter_invalid:
    mov_s r1,1
filter_reply:
    st_s r1,[r14,12]
    pop_s r0
    bl irq_unlock
    b stock_reply

/* Claim the diagnostic exclusion word across the stock RF call. The PLL
   runs with normal interrupts; only admission and publication are atomic. */
retune:
    cmp r13,16
    bne version
    bl irq_lock
    ld r1,[state]
    ld r2,[state+4]
    or.f r1,r1,r2
    bnz retune_busy
    ld_s r1,[r14,12]
    mov r3,freq_min
    cmp r1,r3
    blo retune_fallback
    cmp r1,freq_max
    bhi retune_fallback
    mov r2,retune_limits
retune_interval:
    ld.ab r4,[r2,4]
    cmp r1,r4
    blo retune_check_current
    mov r3,r4
    b retune_interval
retune_check_current:
    ld r1,[0xf6b258]
    cmp r1,r3
    blo retune_fallback
    cmp r1,r4
    bhs retune_fallback
    mov r1,1
    st r1,[state+4]
    bl irq_unlock
    ld_s r0,[r14,12]
    bl stock_fast_retune
    bl irq_lock
    ld.di r1,[0x852014]
    tst r1,0x40000000
    bz retune_unlocked
    ld_s r1,[r14,12]
    st r1,[0xf6b258]
    st r1,[0xf6cd1c]          /* also 0xf6ccd8 + 0x44 */
    st r1,[0xf6cb8c]          /* also 0xf6cb48 + 0x44 (stats & re-acq) */
    push_s r0
    bl set_rf2c_notch
    pop_s r0
    mov_s r1,0
    st r1,[0xf6d0c0]          /* drop stale ISDB-T AFC override */
    b retune_release
retune_unlocked:
    mov_s r1,3
retune_release:
    mov_s r2,0
    st r2,[state+4]
    b retune_reply
retune_busy:
    mov_s r1,2
    b retune_reply
retune_fallback:
    mov_s r1,1
retune_reply:
    st_s r1,[r14,12]
    bl irq_unlock
    b stock_reply

    .macro inc64 addr,off,step
    ld r0,[\addr,\off]
    add.f r0,r0,\step
    st r0,[\addr,\off]
    ld r0,[\addr,\off+4]
    adc r0,r0,0
    st r0,[\addr,\off+4]
    .endm
/* r16=profile, r17=bank bytes, r18=next bank base, r19=DMA cursor,
   r20=remaining frame banks, r21=unsubmitted banks, r22=unread bytes, r25=TX cursor. */
    .balign 4
stream:
    push_s blink
    .irp R,r13,r15,r16,r17,r18,r19,r20,r21,r22,r23,r24,r25,r26,r27
    push \R
    .endr
    mov r13,state
    mov r15,dma
    mov r0,0
    .irp off,32,36,40,44,48,52,56,60,64,68,72,76,80,84,88,92,96,100,104,108,112,116
    st r0,[r14,\off]
    .endr
    ld r0,[r14,gains]
    lsr r1,r0,24
    cmp r1,11
    bhi invalid
    ldb r1,[r14,gains+2]
    cmp r1,7
    bhi invalid
    ldb r1,[r14,gains+1]
    cmp r1,5
    bhi invalid
    and r0,r0,255
    breq r0,0,valid_pga
    sub r0,r0,6
    cmp r0,83
    bhi invalid
valid_pga:
    ld r0,[r14,12]
    cmp r0,0
    beq invalid
    ld r0,[r14,16]
    cmp r0,profile_count
    bhs invalid
    asl r0,r0,6
    add r16,r0,profiles
    ld r1,[r16,28]
    ld r2,[r14,20]
    cmp r2,r1
    bhi invalid
claim:
    bl irq_lock
    mov r18,r0
    ld r0,[r13]
    cmp r0,7
    beq locked_out
    cmp r0,0
    bne busy
    ld r0,[r13,4]
    cmp r0,0
    bne busy
    .irp off,28,60,92
    ld r0,[descs+\off]
    cmp r0,0
    bne busy
    .endr
    ld r0,[0xf6ac74]          /* registered by stock transport setup */
    cmp r0,tx_done
    bne busy
    ld r0,[0xf6b258]
    ld r1,[r14,24]
    cmp r1,r0
    bne busy
    ld r0,[0xf6cd1c]
    cmp r1,r0
    bne busy
    cmp r0,0
    beq busy
    ld.di r0,[mux]
    cmp r0,0
    bne busy
    ldw r0,[0xf6cc7c]
    cmp r0,99
    beq busy
    cmp r0,100
    beq busy
    ld.di r0,[r15,4]
    cmp r0,0xe50000
    bne busy
    ld.di r0,[r15,8]
    cmp r0,0xe50000+3760
    bne busy
    ld.di r0,[r15]
    tst r0,0x20008
    bne busy
    ld r0,[0xf6cc50]
    cmp r0,8
    bne busy
    ld.di r0,[r15,0x40]
    tst r0,done
    bne busy
    ld.di r0,[r15,0x3c]
    tst r0,done
    bne busy
    mov r0,1
    st r0,[r13]
    mov r0,r18
    bl irq_unlock
    .macro save off,dst
    ld.di r0,[r15,\off]
    st r0,[r13,\dst]
    .endm
    save 0,8
    save 0x14,12
    save 0x18,16
    save 0x30,20
    save 0x34,24
    save 0x40,28
    ld.di r0,[tap]
    st r0,[r13,32]
    mov r1,0
    st r1,[r13,40]
    st r1,[r13,44]
    mov r1,0x40004000
    st r1,[r13,48]
    ld r18,[r16,8]
    cmp r18,dccm
    bne configure
    mov r0,dccm
    mov r1,loan_backup
    bl copy_pages
configure:
    ld r0,[r14,16]
    mov r1,profile_pll2
    add2 r1,r1,r0
    ld r20,[r1]
    cmp r20,0
    bne configure_pll2
    ld r0,[r16,16]
    cmp r0,8
    beq read_clock
    bl change_clock
    cmp r0,1
    bne clock_error
    /* Slot count is independent of wire format. Clobbers r7. */
    .macro cmp_dual_slot profile
    ld r7,[\profile,36]
    cmp r7,2
    .endm
read_clock:
    cmp r16,profiles+64*profile_raw19
    bne check_dual_clock
    /* get_clock returns a fixed 244 MHz for selector 12. set_clock records
       the selected PLL2 multiplier and the crystal-derived bus frequency. */
    ld r0,[0xf6ac6c]
    cmp r0,255000000
    bne clock_error
    ld r1,[0xf67890]
    cmp r1,146
    bne clock_error
    b private_clock_ready
check_dual_clock:
    cmp_dual_slot r16
    bne stock_clock_report
    /* Confirm the actual PLL words as well as the ROM clock report. */
    ld r4,[r14,16]
    mov r5,profile_multipliers
    ldb r4,[r5,r4]
    ld r2,[0x40240]
    cmp r2,12000000
    mov.eq r2,0x200ccc03
    mov.ne r2,0x200ccc04
    mov.eq r3,0x200c0002
    mov.ne r3,0x20100002
    asl r5,r4,8
    or r3,r3,r5
    ld.di r0,[0x900008]
    cmp r0,r2
    bne clock_error
    ld.di r0,[pll2]
    cmp r0,r3
    bne clock_error
    ld.di r0,[pll_gate]
    and r0,r0,48
    cmp r0,48
    bne clock_error
    ld r0,[0xf6ac6c]
    cmp r0,272000000
    bne clock_error
    ld r1,[0xf67890]
    cmp r1,r4
    bne clock_error
private_clock_ready:
    ld r0,[r16,20]
    st r0,[0xf6cc58]
    b report_clocks
stock_clock_report:
    bl get_clock
    bl read_pll2_m
    mov r1,r0
    ld r0,[0xf6cc58]
    b report_clocks
configure_pll2:
    ld r0,[0x40240]
    cmp r0,12000000
    bne clock_error
    bl irq_lock
    mov r17,r0
    ld.di r1,[pll_gate]
    tst r1,16
    bz pll2_unavailable
    ld.di r1,[pll2]
    tst r1,255
    bz pll2_unavailable
    st r1,[r13,saved_pll2]
    bl write_pll2
    cmp r0,0
    beq clock_error
    ld r0,[r16,20]
    lsr r1,r20,8
    and r1,r1,0x3ff
report_clocks:
    st r0,[r14,sysclk]
    ld r2,[r16,20]
    cmp r0,r2
    bne clock_error
    st r1,[r14,pll2_m]
    ld r19,[r14,gains]
    cmp r19,0
    beq gains_ready
    bl irq_lock
    mov r17,r0
    lsr r2,r19,24
    cmp r2,0
    beq apply_rf_lna
    cmp r2,8
    bhs apply_narrow_lpf
    ld.di r1,[rf04]
    st r1,[r13,saved_rf04]
    asl r2,r2,3
    mov r1,0x38
    mov r0,rf04
    bl stock_masked_write
    mov r1,0x38
    st r1,[r13,rf04_mask]
    b lpf_applied
apply_narrow_lpf:
    ld r1,[stock_lpf_ram]
    and r1,r1,7
    asl r1,r1,3
    st r1,[r13,saved_rf04]
    sub r2,r2,8
    mov r1,narrow_lpf_codes
    ldb r2,[r1,r2]
    asl r2,r2,3
    mov r1,0x38
    mov r0,rf04
    bl stock_masked_write
    mov r1,0x38
    st r1,[r13,rf04_mask]
    ld.di r1,[rf40]
    or r1,r1,0x40000000
    st r1,[r13,saved_rf40]
    mov r0,rf40
    mov r1,0x40000000
    mov r2,0
    bl stock_masked_write
    mov r1,0x40000000
    st r1,[r13,rf40_mask]
lpf_applied:
    bic.f r19,r19,0xff000000
    bz gains_unlock
apply_rf_lna:
    ldb r0,[r14,gains+1]
    breq r0,0,apply_main_gain
    ld r1,[r14,24]
    cmp r1,band3_start
    bhs apply_main_gain
    ld r2,[r13,rf40_mask]
    brne r2,0,apply_rf_lna_write
    ld.di r1,[rf40]
    st r1,[r13,saved_rf40]
apply_rf_lna_write:
    sub r0,r0,1
    mov r1,vhf_lna_codes
    ldb r0,[r1,r0]
    bl stock_set_vhf_coupling
    ld r0,[r13,rf40_mask]
    or r0,r0,0x7e00
    st r0,[r13,rf40_mask]
    bic.f r19,r19,0xff00     /* The LNA request was fulfilled on RF40. */
    bz gains_unlock
apply_main_gain:
    ld.di r1,[rf_gain]
    st r1,[r13,saved_gain]
    mov r20,0
    ldb r0,[r14,gains]
    breq r0,0,apply_lna
    bl stock_set_pga
    mov r20,0x7fc00
apply_lna:
    lsr r0,r19,8
    and r0,r0,255
    breq r0,0,apply_mixer
    sub r0,r0,1
    mov r1,stock_lna_table
    add2 r1,r1,r0
    ld r0,[r1]
    bl stock_set_lna
    or r20,r20,0x3f
apply_mixer:
    ldb r0,[r14,gains+2]
    breq r0,0,hold_gains
    sub r0,r0,1
    mov r1,stock_mixer_table
    add2 r1,r1,r0
    ld r2,[r1]
    asl r2,r2,6
    mov r1,0x3c0
    mov r0,rf_gain
    bl stock_masked_write
    or r20,r20,0x3c0
hold_gains:
    st r20,[r13,gain_mask]
gains_unlock:
    mov r0,r17
    bl irq_unlock
gains_ready:
    ld r1,[r13,28]
    bclr r1,r1,10
    st.di r1,[r15,0x40]
    ld r17,[r16]
    st.di r17,[r15,0x30]
    asl r17,r17,2
    st.di r18,[r15,0x14]
    ld r0,[r16,12]
    st.di r0,[r15,0x18]
    mov r0,0
    st.di r0,[tap]
    st.di r0,[r15,0x34]
    mov r0,done
    st.di r0,[r15]
    mov r0,0
    st.di r0,[r15]
    /* Pre-initialize constant IQB4 header words and scatter descriptors before starting DMA. */
    ld r5,[r14,16]
    mov r3,profile_formats
    ldb r3,[r3,r5]
    asl r3,r3,8
    or r5,r5,r3
    mov r6,0
    ld r7,[r16,36]
init_slots:
    asl r0,r6,5
    add r3,r0,descs
    add2 r1,r16,r6
    ld r4,[r1,40]
    mov r0,block_tag
    st r0,[r4]
    ld r0,[r14,12]
    st r0,[r4,4]
    ld r0,[r14,24]
    st r0,[r4,20]
    st r5,[r4,24]
    mov r0,0x010b02b5
    st r0,[r3]
    mov_s r0,5
    stw r0,[r3,6]
    add r0,r3,12
    st r0,[r3,8]
    st r4,[r3,12]
    mov_s r0,0
    st r0,[r3,16]
    st r0,[r3,20]
    add r6,r6,1
    cmp r6,r7
    blo init_slots
    mov r0,0
    st r0,[r13,52]
    st r0,[r13,72]
    st r0,[r13,hold_banks]
    mov r19,r18
    mov r21,0
    mov r22,0
    mov r23,0                /* dual slot: complete frames still awaiting submission */
    mov r25,0
    ld.di r24,[timer]
    st r24,[r13,84]          /* time of last observed cursor progress */
    st r24,[r13,88]          /* last time accumulated into the 64-bit elapsed count */
    mov r0,1
    st.di r0,[mux]
    mov r0,8
    st.di r0,[r15]
    ld r26,[r16,8]
    ld r27,[r16,12]
    .include "profiles.inc"
next_bank:
    cmp_dual_slot r16
    bne service_bank
    /* Opening a free TX slot consumes no input headroom. Keep a bounded
       hold across the frame boundary until the backlog subsides. */
    ld r0,[r13,hold_banks]
    breq r0,0,can_hold_irqs
    sub.f r0,r0,1
    bz end_hold
    asl r1,r17,1
    /* Six packs drain only ~1.3 banks at 20 Msps. Then release as
       soon as 7.5 banks are free (IRQ plus next pack took up to 7).
       Cap at 35 packs (~7.7 banks drained) to bound HIF latency. */
    cmp r0,hold_extension+1
    mov.lo r1,38*dual_slot_words
    cmp r1,r22
    bhs end_hold
    st r0,[r13,hold_banks]
    b service_bank
end_hold:
    bl end_irq_hold
    b service_bank
can_hold_irqs:
    /* Below eight banks there is room for an IRQ and a pack.
       Avoid delaying HIF completions needed to recycle the next slot. */
    cmp r22,32*dual_slot_words
    blo service_bank
    bl irq_lock
    st r0,[r13,saved_irq]
    mov r0,6+hold_extension
    st r0,[r13,hold_banks]
service_bank:
    mov r10,32768
    cmp r22,r17
    bhs bank_ready
    ld r0,[r13,hold_banks]
    breq r0,0,poll
    bl end_irq_hold
poll:
    bl observe
    cmp r22,r17
    bhs bank_ready
    ld r0,[r13,84]
    sub r0,r0,r24
    ld r1,[r16,24]
    cmp r0,r1
    bhs no_progress
    sub.f r10,r10,1
    bnz poll
no_progress:
    mov r9,1
    st r9,[r14,stage]
    mov r0,1
    b stop
bank_ready:
    mov r9,4
    sub r0,r27,r26
    cmp r22,r0
    bhs lost
    brne r25,0,append_bank
    ld r1,[r14,first_ready]
    brne r1,0,have_first_ready
    ld r5,[r13,88]
    sub r5,r5,r24
    st r5,[r14,elapsed]
    st r5,[r14,first_ready]
    st r24,[r13,88]
have_first_ready:
    ld_s r2,[r13,72]
    asl r0,r2,5
    add r3,r0,descs
    ld r0,[r3,28]
    cmp r0,0
    beq slot_ready
    cmp_dual_slot r16
    bne queue_full
    /* A completion can release this slot within the remaining input
       headroom. Bound the wait even if DMA makes no further progress. */
    ld r0,[r13,hold_banks]
    breq r0,0,start_slot_wait
    bl end_irq_hold
start_slot_wait:
    mov r20,r24              /* callee-saved across msg_submit */
wait_dual_slot:
    bl observe
    sub r0,r20,r24
    ld r1,[r16,24]
    cmp r0,r1
    bhs queue_full
    cmp r22,64*dual_slot_words
    bhs queue_full
    ld_s r2,[r13,72]
    asl r0,r2,5
    add r3,r0,descs
    ld r0,[r3,28]
    /* The wait ran with IRQs enabled. Recheck the new DMA backlog
       before packing the first bank into the released slot. */
    cmp r0,0
    beq can_hold_irqs
    breq r23,0,wait_dual_slot
    cmp r22,32*dual_slot_words
    bhi wait_dual_slot
    bl try_kick_hif
    b wait_dual_slot
slot_ready:
    st r3,[r13,76]
    add2 r1,r16,r2
    ld r4,[r1,40]
    st r4,[r13,80]
    ld r0,[r1,52]
    ld r1,[r14,20]
    breq r1,0,frame_banks_ready
    ld r2,[r14,packed_count]
    sub r1,r1,r2
    min r0,r0,r1
frame_banks_ready:
    mov r20,r0
    st r0,[r4,16]
    ld r0,[r14,packed_count]
    add.f r0,r0,1
    st r0,[r4,8]
    ld r0,[r14,packed_count+4]
    adc r0,r0,0
    st r0,[r4,12]
    add r25,r4,28
append_bank:
    mov r2,r25
    mov r1,r18
    cmp r16,profiles+64*profile_fir4
    beq fir_bank
    /* r23 counts pending frames on the dual path. Only ordinary profiles
       use it for per-bank timing. r17 is bytes per bank, 16 per quartet. */
    lsr r10,r17,4
    sub lp_count,r10,1
    ld r4,[r14,16]
    mov r5,profile_formats
    ldb r4,[r5,r4]
    cmp_dual_slot r16
    beq select_packer
    ld.di r23,[timer]
    mov.f r23,r23
select_packer:
    cmp r4,2
    beq xor24_setup
    mov r7,0x0ff00ff0
    ld.ab.di r0,[r1,4]
    ld.ab.di r3,[r1,4]
    ld.ab.di r4,[r1,4]
    ld.ab.di r8,[r1,4]
    .macro signed_quad prefetch
    and r5,r0,r7
    and r6,r3,r7
    .if \prefetch
    ld.ab.di r0,[r1,4]
    .endif
    and r9,r4,r7
    ror r6,r6,24
    .if \prefetch
    ld.ab.di r3,[r1,4]
    .endif
    and r11,r8,r7
    or r5,r5,r6
    .if \prefetch
    ld.ab.di r4,[r1,4]
    .endif
    ror r11,r11,24
    st.ab r5,[r2,4]
    or r9,r9,r11
    .if \prefetch
    ld.ab.di r8,[r1,4]
    .endif
    st.ab r9,[r2,4]
    .endm
pack_full_range:
    lp full_range_last
    signed_quad 1
full_range_last:
    signed_quad 0
    b packed
fir_bank:
    .irp R,16,17,18,19
    st r\R,[r13,56+4*(\R-16)]
    .endr
    mov r7,0x0fff0fff
    mov r8,0x08000800
    mov r10,0xff00ff00
    ld r12,[r13,48]
    mov lp_count,profile_fir4_words/8-1
    ld.di r23,[timer]
    ld.ab.di r0,[r1,4]
    ld.ab.di r3,[r1,4]
    and r0,r0,r7
    xor r0,r0,r8
    ld.ab.di r4,[r1,4]
    and r3,r3,r7
    xor r3,r3,r8
    ld.ab.di r5,[r1,4]
    /* Keep both 12-bit lanes unsigned. Each pair contributes 5*a+3*b
       to this output and 3*a+5*b to the next; the maximum sum is 65520. */
    .macro fir_quad a,b,c,d,na,nb,nc,nd,more
    .if \more
    ld.ab.di \na,[r1,4]
    .endif
    add r6,\a,\b
    and \c,\c,r7
    xor \c,\c,r8
    add1 r6,r6,r6
    .if \more
    ld.ab.di \nb,[r1,4]
    .endif
    add1 r9,r6,\a
    add1 r11,r6,\b
    and \d,\d,r7
    xor \d,\d,r8
    add r9,r9,r12
    .if \more
    ld.ab.di \nc,[r1,4]
    .endif
    add r6,\c,\d
    and r9,r9,r10
    lsr r9,r9,8
    add1 r6,r6,r6
    .if \more
    ld.ab.di \nd,[r1,4]
    .endif
    add1 \c,r6,\c
    add1 r12,r6,\d
    add \c,\c,r11
    and \c,\c,r10
    or \c,\c,r9
    st.ab \c,[r2,4]
    .if \more
    and \na,\na,r7
    xor \na,\na,r8
    and \nb,\nb,r7
    xor \nb,\nb,r8
    .endif
    .endm
fir_loop:
    lp fir_end
    fir_quad r0,r3,r4,r5,r16,r17,r18,r19,1
    fir_quad r16,r17,r18,r19,r0,r3,r4,r5,1
fir_end:
    fir_quad r0,r3,r4,r5,r16,r17,r18,r19,1
    fir_quad r16,r17,r18,r19,r0,r3,r4,r5,0
    st r12,[r13,48]
    .irp R,16,17,18,19
    ld r\R,[r13,56+4*(\R-16)]
    .endr
    b packed

/* Each XOR puts one nibble from each lane of d into the unused high bits.
   Recover d from those bits before undoing the three XORs on the host. */
    .macro xor_group next
    bic r0,r0,r7
    bic r3,r3,r7
    bic r4,r4,r7
    bic r5,r5,r7
    asl r8,r5,12
    xor r8,r8,r0
    .if \next
    ld.ab.di r0,[r1,4]
    .endif
    st.ab r8,[r2,4]
    asl r9,r5,8
    xor r9,r9,r3
    .if \next
    ld.ab.di r3,[r1,4]
    .endif
    st.ab r9,[r2,4]
    asl r10,r5,4
    xor r10,r10,r4
    .if \next
    ld.ab.di r4,[r1,4]
    ld.ab.di r5,[r1,4]
    .endif
    st.ab r10,[r2,4]
    .endm
xor24_setup:
    mov r7,0xf000f000
    .irp dst,0,3,4,5
    ld.ab.di r\dst,[r1,4]
    .endr
pack_xor24:
    lp xor24_last
    xor_group 1
xor24_last:
    xor_group 0
packed:
    mov r25,r2
    bl observe
    sub r2,r27,r26
    mov r9,6
    cmp r22,r2
    bhs lost
    sub r22,r22,r17
    add r18,r18,r17
    cmp r18,r27
    mov.eq r18,r26
    cmp_dual_slot r16
    beq bank_accounted
    sub r23,r23,r24
    ld r1,[r14,pack_min]
    breq r1,0,store_pack_min
    cmp r23,r1
    bhs keep_pack_min
store_pack_min:
    st r23,[r14,pack_min]
keep_pack_min:
    ld r1,[r14,pack_max]
    cmp r23,r1
    blo keep_pack_max
    beq keep_pack_max
    st r23,[r14,pack_max]
keep_pack_max:
    inc64 r14,pack_sum,r23
bank_accounted:
    add r21,r21,1
    sub.f r20,r20,1
    bz submit_frame
    cmp_dual_slot r16
    bne check_pending_slot
    breq r23,0,check_mid_elapsed
dual_slot_kick_window:
    ld r0,[r13,hold_banks]
    brne r0,0,dual_slot_kick_done
    cmp r22,32*dual_slot_words
    bhi dual_slot_kick_done
    /* At four to eight unread banks only start an idle HIF. */
    mov r5,2
    cmp r22,12*dual_slot_words
    mov.hi r5,1
    bl kick_with_limit
    breq r20,0,submit_after_kick
    bl observe
dual_slot_kick_done:
    breq r20,0,submit_after_kick
    b check_mid_elapsed
check_pending_slot:
    asl r0,r17,1
    cmp r22,r0
    bhi check_mid_elapsed
    ld r2,[r13,52]
    asl r0,r2,5
    add r3,r0,descs
    ld r0,[r3,28]
    brne r0,2,check_mid_elapsed
    bl try_kick_hif
    bl observe
check_mid_elapsed:
    cmp r20,2
    bne next_bank
    ld r5,[r13,88]
    sub r5,r5,r24
    inc64 r14,elapsed,r5
    st r24,[r13,88]
    b next_bank
submit_frame:
    inc64 r14,packed_count,r21
    mov r21,0
    ld r3,[r13,76]
    ld r4,[r13,80]
    sub r1,r25,r4
    mov r25,0
    add r0,r1,8
    stw r0,[r3,4]
    st r1,[r3,24]
    mov_s r0,2
    st r0,[r3,28]
    ld r2,[r13,72]
    add r2,r2,1
    ld r0,[r16,36]
    cmp r2,r0
    mov.eq r2,0
    st r2,[r13,72]
    cmp_dual_slot r16
    bne kick_after_frame
    add r23,r23,1
    b dual_slot_kick_window
kick_after_frame:
    asl r0,r17,1
    cmp r22,r0
    bhi submit_after_kick
    bl try_kick_hif
submit_after_kick:
    ld r0,[r14,20]
    breq r0,0,after_submit
    ld r1,[r14,packed_count]
    cmp r1,r0
    bhs stream_done
after_submit:
    bl observe
    b next_bank
stream_done:
    mov r0,0
    b stop
end_irq_hold:
    mov r0,0
    st r0,[r13,hold_banks]
    ld r0,[r13,saved_irq]
    b irq_unlock
/* Keep USB hardware double-buffered (<= 2 descriptors in HIF) so msg_submit
   never collides with two back-to-back HIF completion interrupts. */
try_kick_hif:
    mov r5,2
kick_with_limit:
    ld r2,[r13,52]
    asl r0,r2,5
    add r3,r0,descs
    ld r0,[r3,28]
    brne r0,2,kick_done
    ld r0,[descs+28]
    ld r1,[descs+60]
    ld r4,[descs+92]
    and r0,r0,1
    and r1,r1,1
    and r4,r4,1
    add r0,r0,r1
    add r0,r0,r4
    cmp r0,r5
    bhs kick_done
    cmp_dual_slot r16
    bne submit_descriptor
    sub r23,r23,1
submit_descriptor:
    push_s blink
    mov_s r0,1
    st r0,[r3,28]
    ld r4,[r3,12]
    ld r4,[r4,16]
    inc64 r14,submitted,r4
    inc64 r14,frames,1
    ld r2,[r13,52]
    add r2,r2,1
    ld r0,[r16,36]
    cmp r2,r0
    mov.eq r2,0
    st r2,[r13,52]
    mov r0,r3
    bl msg_submit
    pop_s blink
kick_done:
    j_s [blink]
/* Bound the time between observations before unwrapping the modulo cursor.
   Store the earlier timestamp so a preemption around the cursor is included. */
observe:
    ld.di r3,[timer]
    ld.di r2,[r15,0x24]
    ld.di r1,[timer]
    sub r4,r24,r1
    ld r0,[r16,24]
    mov r9,2
    cmp r4,r0
    bhs lost
    mov r24,r3
    mov r9,3
    tst r2,3
    bnz lost
    cmp r2,r26
    blo lost
    cmp r2,r27
    bhs lost
    sub r1,r27,r26
    sub.f r5,r2,r19
    mov r19,r2
    add.mi r5,r5,r1
    /* Allow two tick edges and a DMA burst at the observation boundary. */
    add r4,r4,3
    cmp r16,profiles+64*profile_raw19
    cmp.ne r16,profiles+64*profile_raw20
    bne ordinary_slope
    /* At the 990 kHz timer floor raw19 allows 79 bytes/tick and raw20 allows 81. */
    add2 r0,r4,r4
    asl r0,r0,4
    cmp r16,profiles+64*profile_raw20
    beq raw20_slope
    sub r4,r0,r4
    b check_slope
raw20_slope:
    add r4,r0,r4
    b check_slope
ordinary_slope:
    /* full13 also fits this bound: 4 * 13.6 MHz / 990 kHz < 55. */
    asl r4,r4,6
check_slope:
    mov r9,5
    cmp r5,r4
    bhi lost
    add r22,r22,r5
    breq r5,0,observed
    st r24,[r13,84]
observed:
    j_s [blink]
lost:
    st r9,[r14,stage]
    mov r0,2
    b stop
queue_full:
    mov r0,5
stop:
    st r19,[r14,cursor]
    mov r19,r0
    ld r0,[r13,hold_banks]
    breq r0,0,irqs_restored
    bl end_irq_hold
irqs_restored:
    breq r21,0,flushed_packed
    inc64 r14,packed_count,r21
flushed_packed:
    mov r0,0
    st.di r0,[mux]
    st.di r0,[r15]
    ld r5,[r13,88]
    sub r5,r5,r24
    inc64 r14,elapsed,r5
    /* The producer is gated. Stop is ordered by MMIO readback; restoring
       the saved (disabled) CTRL is a second stop before returning the pages. */
    mov r2,128
wait_dma_stop:
    ld.di r1,[r15]
    tst r1,8
    bz dma_stopped
    sub.f r2,r2,1
    bnz wait_dma_stop
    mov r19,7
    mov r0,7
    st r0,[r14,stage]
dma_stopped:
    ld r0,[r14,packed_count]
    ld r1,[r14,packed_count+4]
producer_count:
    cmp r22,r17
    blo producer_done
    sub r22,r22,r17
    add.f r0,r0,1
    adc r1,r1,0
    b producer_count
producer_done:
    st r0,[r14,producer]
    st r1,[r14,producer+4]
    mov r0,done
    st.di r0,[r15,0x44]
    .macro restore off,src
    ld r0,[r13,\src]
    st.di r0,[r15,\off]
    .endm
    restore 0,8
    restore 0x40,28
    restore 0x34,24
    restore 0x30,20
    restore 0x18,16
    restore 0x14,12
    ld r0,[r13,32]
    st.di r0,[tap]
    ld r1,[r13,gain_mask]
    ld r2,[r13,rf40_mask]
    or r1,r1,r2
    ld r2,[r13,rf04_mask]
    or.f r1,r1,r2
    bz return_loan
    bl irq_lock
    mov r17,r0
    .macro restore_gain reg,mask,saved,skip
    ld r1,[r13,\mask]
    breq r1,0,\skip
    mov r0,0
    st r0,[r13,\mask]
    ld r2,[r13,\saved]
    and r2,r2,r1
    mov r0,\reg
    bl stock_masked_write
    .endm
    restore_gain rf_gain,gain_mask,saved_gain,restore_rf40
restore_rf40:
    restore_gain rf40,rf40_mask,saved_rf40,restore_rf04
restore_rf04:
    restore_gain rf04,rf04_mask,saved_rf04,restored_gains
restored_gains:
    mov r0,r17
    bl irq_unlock
    b return_loan
pll2_unavailable:
    mov r0,r17
    bl irq_unlock
clock_error:
    mov r19,6
    mov r0,8
    st r0,[r14,stage]
return_loan:
    ld r0,[r16,8]
    cmp r0,dccm
    bne flush_or_drop_tx
    mov r0,loan_backup
    mov r1,dccm
    bl copy_pages
flush_or_drop_tx:
    /* Any clock change requires all HIF completions and the settle interval. */
    ld r17,[r13,saved_pll2]
    ld r0,[r16,16]
    cmp r0,8
    mov.ne r17,1
    breq r19,0,drain_queued_tx
    .irp off,28,60,92
    ld r0,[descs+\off]
    cmp r0,2
    mov.eq r0,0
    st r0,[descs+\off]
    .endr
    b check_clock_restore
drain_queued_tx:
    bl try_kick_hif
    ld r0,[descs+28]
    ld r1,[descs+60]
    ld r2,[descs+92]
    breq r0,2,start_wait_tx
    breq r1,2,start_wait_tx
    breq r2,2,start_wait_tx
check_clock_restore:
    cmp r17,0
    beq release_owner
start_wait_tx:
    /* Completion callbacks run with interrupts enabled. Keep the USB clock
       unchanged until every submitted descriptor has been returned. */
    ld.di r20,[timer]
    mov r21,8000000
wait_tx:
    sub.f r21,r21,1
    bz restore_failed
    ld.di r0,[timer]
    sub r0,r20,r0
    cmp r0,500000
    bhs restore_failed
    bl try_kick_hif
    ld r0,[descs+28]
    ld r1,[descs+60]
    ld r2,[descs+92]
    breq r19,0,wait_all
    or r0,r0,r1
    or.f r0,r0,r2
    bnz wait_tx
    b after_wait_tx
wait_all:
    breq r0,2,wait_tx
    breq r1,2,wait_tx
    breq r2,2,wait_tx
    breq r17,0,release_owner
    or r0,r0,r1
    or.f r0,r0,r2
    bnz wait_tx
after_wait_tx:
    ld.di r20,[timer]
settle_tx:
    sub.f r21,r21,1
    bz restore_failed
    ld.di r0,[timer]
    sub r0,r20,r0
    cmp r0,2000
    blo settle_tx
    ld r20,[r13,saved_pll2]
    brne r20,0,restore_pll2
    mov r0,8
    bl change_clock
    cmp r0,1
    bne restore_failed
    bl get_clock
    ld r0,[0xf6cc58]
    cmp r0,180000000
    bne restore_failed
    mov r0,90
    stw r0,[0xf6ccb8]
    b release_owner
restore_pll2:
    bl irq_lock
    mov r17,r0
    bl write_pll2
    mov r1,0
    st r1,[r13,saved_pll2]
    cmp r0,0
    bne release_owner
restore_failed:
    mov r19,7
    mov r0,9
    st r0,[r14,stage]
release_owner:
    bl irq_lock
    mov r18,r0
    ld r1,[r13,44]
    st r1,[r14,completions]
    ld r1,[r13,40]
    st r1,[r14,completions+4]
    mov r1,0
    cmp r19,7
    mov.eq r1,7
    st r1,[r13]
    mov r0,r18
    bl irq_unlock
    mov r0,r19
    b finish
/* Caller holds irq_lock (token r17). Program only PLL2 from the packed word
   in r20, then unlock and check both its divider and the independent gate. */
    .balign 4
write_pll2:
    push_s blink
    mov r0,1
    lsr r1,r20,26
    and r1,r1,2
    and r2,r20,255
    lsr r3,r20,8
    and r3,r3,0x3ff
    lsr r4,r20,18
    and r4,r4,255
    lsr r5,r20,29
    and r5,r5,1
    bl pll_set
    mov r0,r17
    bl irq_unlock
    ld.di r0,[pll_gate]
    and r0,r0,16
    ld.di r1,[pll2]
    cmp r1,r20
    mov.ne r0,0
    pop_s blink
    j_s [blink]
    .balign 4
change_clock:
    push_s blink
    push_s r0
    mov r1,0x52990
    mov r2,21
    brne r0,12,apply_clock
    select_bus_clock raw16_clocks
    mov r2,2
apply_clock:
    bl set_clock
    pop_s r1
    cmp r0,1
    bne clock_return
    st r1,[0xf6cc50]
    /* The native ISDB-T frontend selects its signal path after PLL setup
       and latches it with the 4, 0, 1 sequence at 0x840258. */
    bl frontend_mode
    ld r0,[0xf6cc50]
    cmp r0,8
    mov.eq r1,11
    mov.ne r1,1
    ld.di r0,[0x8400e0]
    cmp r0,r1
    mov.eq r0,1
    mov.ne r0,0
clock_return:
    pop_s blink
    j_s [blink]
    .balign 4
copy_pages:
    mov lp_count,2048
copy_loop:
    lp copy_end
    ld.ab.di r2,[r0,4]
    st.ab.di r2,[r1,4]
copy_end:
    j_s [blink]
busy:
    mov r0,r18
    bl irq_unlock
    mov r0,3
    b finish
locked_out:
    mov r0,r18
    bl irq_unlock
    mov r0,9
    st r0,[r14,stage]
    mov r0,7
    b finish
invalid:
    mov r0,4
finish:
    st r0,[r14,status]
    .irp R,r27,r26,r25,r24,r23,r22,r21,r20,r19,r18,r17,r16,r15,r13
    pop \R
    .endr
    pop_s blink
    j_s [blink]
/* Band 1 (84..150 MHz) RF-stage harmonic filter (0x85202c[27:20]):
   0x90 in 94.2..97.2 MHz suppresses 5x ISDB-T and 9x 800 MHz LTE without
   hurting fundamental sensitivity; 0x00 elsewhere preserves 9x 700 MHz rejection.
   Input: r1 = tuned frequency in Hz. Clobbers r0..r3; preserves r13..r27. */
    .balign 4
set_rf2c_notch:
    cmp r1,84000000
    blo rf2c_notch_done
    cmp r1,150000000
    bhs rf2c_notch_done
    mov r2,0
    cmp r1,94200000
    blo rf2c_notch_write
    cmp r1,97200000
    bhi rf2c_notch_write
    mov r2,0x09000000
rf2c_notch_write:
    mov r0,rf2c
    mov r1,0x0ff00000
    b stock_masked_write
rf2c_notch_done:
    j_s [blink]
/* Stock calibration measures three 12-bit values per capacitor row, then
   clears the third value in all 64 rows. Keep it for upper VHF. On either
   boundary crossing run the stock calibration pulse before programming M/SD. */
select_vco_table:
    push_s blink
    push_s r0
    mov r1,r16
    bl set_rf2c_notch
    pop_s r0
    pop_s blink
    mov r1,0
    cmp r16,vco_high_start
    blo vco_policy
    cmp r16,band3_start
    mov.lo r1,1
vco_policy:
    ld r2,[full_vco_table]
    cmp r1,r2
    beq same_vco_table
    st r1,[full_vco_table]
    b stock_recalibrate
same_vco_table:
    cmp r0,0
    bne stock_pll_program
    ld.di r0,[r14,0x6c]
    b stock_lock_check
trim_vco_table:
    ld r1,[full_vco_table]
    cmp r1,0
    bne vco_table_ready
    push_s blink
    mov_s r0,0
    b stock_trim_table
vco_table_ready:
    j_s [blink]
    .balign 4
/* A tick posted before DMA admission can still reach a stock RF setter.
   Serialize its read/modify/write with both ownership transitions. Preserve
   the caller's interrupt enables and flags, including inside irq_lock. */
guard_gain_write:
    breq r0,rf_gain,write_rf_gain
    breq r0,rf40,write_rf40
    breq r0,rf04,write_rf04
    ld.di r3,[r0]
    b stock_merge_fields
write_rf_gain:
    mov r3,state+gain_mask
    b write_rf_fields
write_rf40:
    mov r3,state+rf40_mask
    b write_rf_fields
write_rf04:
    mov r3,state+rf04_mask
write_rf_fields:
    push r4
    push_s r1
    lr r4,[status32]
    bic r1,r4,6
    flag r1
    ld r1,[sp]
    ld r3,[r3]
    bic r1,r1,r3
    bic r2,r2,r3
    ld.di r3,[r0]
    bic r3,r3,r1
    or r2,r2,r3
    st.di r2,[r0]
    flag r4
    pop_s r1
    pop r4
    j_s [blink]
    .balign 4
code_end:
vhf_lna_codes:
    .byte 0x00,0x20,0x38,0x3e,0x3f
    .balign 4
narrow_lpf_codes:
    .byte 1,5,6,7
    .balign 4
    emit_profiles profiles
retune_limits:
    .long 84000000,150000000,vco_high_start,band3_start,freq_max+1
raw16_clocks:
    .global dccm,backup
