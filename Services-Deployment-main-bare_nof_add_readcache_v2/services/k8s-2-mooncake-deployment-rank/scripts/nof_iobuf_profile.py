#!/usr/bin/env python3
"""Pure v4 IO profile calculation. No kubectl, SSH, allocation or device IO.

Only slot bytes and RAID strip KiB select the IO geometry. CPU, ordinary
memory, worker counts and pool slot counts are not changed by this helper.
"""
import argparse
import json
import shlex

GIB = 1024 ** 3
SMALL_COUNT, SMALL_SIZE, LARGE_COUNT = 16384, 8192, 1024
MAX_IO = 8 * 1024 ** 2
# Paired rank_official + recall_official: 1+2 targets, 2+6 client Pods,
# each client 2Gi hugepages, two masters 1Gi each, and 2Gi node margin.
TARGET_PODS = 3
CLIENT_RESERVE_GIB = 16
MASTER_RESERVE_GIB = 2
NODE_MARGIN_GIB = 2


def power_two(value, minimum, maximum, name):
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum or value & (value - 1):
        raise ValueError(f'{name} must be a power of two in [{minimum}, {maximum}]')
    return value


def profile(slot=1048576, stripe_kib=1024, node_floor='auto'):
    power_two(slot, 8192, MAX_IO, 'slot bytes')
    power_two(stripe_kib, 4, MAX_IO // 1024, 'stripe KiB')
    pool = SMALL_COUNT * SMALL_SIZE + LARGE_COUNT * slot
    # Same pool + 1Gi rule as target_nvme_takeover.sh, with its 2Gi floor.
    pod_gib = max(2, (pool + GIB + GIB - 1) // GIB)
    baseline_node = TARGET_PODS * pod_gib + CLIENT_RESERVE_GIB + MASTER_RESERVE_GIB + NODE_MARGIN_GIB
    if str(node_floor) == 'auto':
        floor = 0
    elif str(node_floor).isascii() and str(node_floor).isdigit() and 1 <= int(node_floor) <= 1048576:
        floor = int(node_floor)
    else:
        raise ValueError('node floor must be auto or a positive GiB integer')
    return dict(slot_bytes=slot, stripe_kib=stripe_kib, pool_bytes=pool,
                iobuf_spec=f'{SMALL_COUNT},{SMALL_SIZE},{LARGE_COUNT},{slot}',
                configured_max_io_bytes=MAX_IO, target_hugepages_gib=pod_gib,
                node_hugepages_gib=max(baseline_node, floor),
                client_reserve_gib=CLIENT_RESERVE_GIB, master_reserve_gib=MASTER_RESERVE_GIB,
                node_margin_gib=NODE_MARGIN_GIB, parallel_target_pods=TARGET_PODS)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--slot', type=int, default=1048576, help='bytes; power of two, 8KiB..8MiB')
    p.add_argument('--stripe-kib', type=int, default=1024, help='KiB; power of two, 4KiB..8MiB')
    p.add_argument('--node-floor-gib', default='auto', help='optional extra lower bound; never caps automatic result')
    p.add_argument('--shell', action='store_true', help='print numeric/quoted exports for the launchers')
    args = p.parse_args()
    try:
        result = profile(args.slot, args.stripe_kib, args.node_floor_gib)
    except ValueError as exc:
        p.error(str(exc))
    if not args.shell:
        print(json.dumps(result, indent=2))
        return
    values = {'NOF_IOBUF_LARGE_BUFSIZE': result['slot_bytes'], 'NOF_RAID_STRIP_KIB': result['stripe_kib'],
              'NOF_IOBUF_SPEC': result['iobuf_spec'], 'NOF_TARGET_HUGEPAGES_GIB': result['target_hugepages_gib'],
              'NOF_HUGEPAGES_2MI_GIB': result['node_hugepages_gib']}
    for key, value in values.items():
        print('export ' + key + '=' + shlex.quote(str(value)))


if __name__ == '__main__':
    main()
