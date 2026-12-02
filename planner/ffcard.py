#!/usr/bin/env python3
"""Per-card CMP 170HX FF plans: derive, in-window check, post-burn verify. OFFLINE.

Works only on JSON written by ff_dump.py and read_defects.py. Opens no device,
writes no register and burns nothing; ff_burn.py stays the only write path.

  derive       --card NAME --dump DUMP --defects DEFECTS --out-dir DIR
               Writes NAME_plan_{0_noop,sm_hbm,pcie,nvlink}.json, rows assigned
               in burn order from the first blank row after the last record.
  check        --dump WINDOW_DUMP PLAN...
               In the burn window, before ff_burn.py: the baseline rows are
               unchanged and every plan row is blank or already holds its
               record. Prints the next record to burn (resumes after a lost window).
  verify       --dump FINAL_DUMP [--defects FINAL_DEFECTS] PLAN...
               After the cold boot: every record burned, nothing else written,
               and the option fields, shadows and defect masks at their targets.
  fingerprint  --dump DUMP
               Hash of the occupied rows, for checks without the baseline file.

check also requires the armed fuse gate in the window dump (ff_dump.py "gate"):
DSOV=0, EN_SW_OVERRIDE=1, EN_PROGRAM=1, DIS_PROGRAM=0, SBFE=0, both PLMs open,
DEBUGCTRL.RWL=0. derive refuses a target that leaves an enabled GPC with no live
TPC, and any plan row inside the IFF window (IFF_RECORD) when the dump has it.

Never emits chain 2 blocks 37/38 (PCIe device ID). Every record may only change
bits inside its target fields; any bit a record would SET is reported.
Exit status: 0 OK, 1 check failed or input refused.
"""
import argparse
import hashlib
import json
import os
import sys

FF_START, FF_END = 222, 487
FORBIDDEN = {(2, 37), (2, 38)}  # PCIE_DEVIDA/B: never burn

SM_HBM = [("OPT_FBIO_DISABLE", 1, 83, 106, "OPT_FBIO_DEFECTIVE"),
          ("OPT_FBPA_DISABLE", 1, 107, 130, "OPT_FBPA_DEFECTIVE"),
          ("OPT_GPC_DISABLE", 1, 131, 138, "OPT_GPC_DEFECTIVE"),
          ("OPT_PES_DISABLE", 1, 251, 274, "OPT_PES_DEFECTIVE"),
          ("OPT_FBP_DISABLE", 1, 307, 318, "OPT_FBP_DEFECTIVE"),
          ("OPT_ROP_L2_DISABLE", 1, 319, 342, "OPT_ROP_L2_DEFECTIVE")] + \
         [("OPT_TPC_DISABLE_GPC%d" % i, 1, 187 + 8 * i, 194 + 8 * i,
           "OPT_TPC_GPC%d_DEFECTIVE" % i) for i in range(8)]
NVLINK = [("OPT_NVLINK_DISABLE", 1, 368, 370, "OPT_NVLINK_DEFECTIVE")]
UNCHANGED = [("OPT_SYS_PIPE_DISABLE", 1, 372, 379), ("OPT_PCIE_DEVIDA", 2, 593, 608),
             ("OPT_PCIE_DEVIDB", 2, 609, 624)]
# PCIe: (chain, block, expected old, new, note). Proven on four dies (the author's
# and three of ours); applied only when the block holds the expected old value.
PCIE = [(2, 39, 0x0782, 0x0580, "DISABLE_GEN3_SPEED (bit1+bit9)"),
        (2, 49, 0x00E4, 0x0024, "BOOT_GEN23 + BOOT_GEN3 disable"),
        (2, 47, 0x0059, 0x0000, "PCIE_MAGIC_BITS_D bits 25,22,26,28 (Gen4)"),
        (2, 46, 0xA000, 0x8000, "PCIE_MAGIC_BITS_D bit19 (Gen4)")]
PCIE_REGISTERS = {"DISABLE_GEN3_SPEED 0x820250": "0x00000000",
                  "BOOT_GEN23_DISABLE 0x82057C": "0x00000000",
                  "BOOT_GEN3_DISABLE 0x820580": "0x00000000",
                  "PCIE_MAGIC_BITS_D 0x820520": "0x00200000"}
# ff_dump.py shadow names checked by verify (the rest have no shadow there).
SHADOWED = ["OPT_GPC_DISABLE", "OPT_FBP_DISABLE", "OPT_FBPA_DISABLE", "OPT_FBIO_DISABLE"] + \
           ["OPT_TPC_DISABLE_GPC%d" % i for i in range(8)]
PLAN_ORDER = ["0_noop", "sm_hbm", "pcie", "nvlink"]
# Window gate (ff_dump.py "gate"): name -> (mask, wanted value). The armed state;
# ff_burn.py re-checks most of these, but not DIS_PROGRAM or EN_SW_OVERRIDE.
GATE_ARMED = {"DSOV": (0xFFFFFFFF, 0), "EN_SW_OVERRIDE": (0xFFFFFFFF, 1),
              "EN_PROGRAM": (0xFFFFFFFF, 1), "DIS_PROGRAM": (0xFFFFFFFF, 0),
              "SBFE": (0xFFFFFFFF, 0), "FUSEWDATA_PLM": (0xFFFFFFFF, 0xFFFFFFFF),
              "FUSECTRL_PLM": (0xFFFFFFFF, 0xFFFFFFFF), "DEBUGCTRL": (0x2, 0)}
# Reported GPC3/GPC4 RECONFIG word (community burn stream: C1/O26 -> 0, SM 104 -> 108).
# Report only: not in the field map, never planned.
RECONFIG_BLOCK = (1, 26)


def iff_window(dump):
    """(start, last) of the IFF window from the dump's IFF_RECORD, or None."""
    v = dump.get("gate", {}).get("IFF_RECORD")
    if v is None:
        return None
    v = int(v, 16)
    return v & 0x1FF, (v >> 16) & 0x1FF


def gate_problems(dump):
    gate = dump.get("gate")
    if not gate:
        return ["dump has no fuse-gate registers: re-dump with the current ff_dump.py"]
    out = []
    for name, (mask, want) in GATE_ARMED.items():
        if name not in gate:
            out.append("gate register %s missing from the dump" % name)
        elif int(gate[name], 16) & mask != want:
            out.append("gate %s = %s (want 0x%X%s)" % (name, gate[name], want,
                                                       " under mask 0x%X" % mask if mask != 0xFFFFFFFF else ""))
    return out


class Refused(Exception):
    pass


def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_rows(dump):
    """{row: word} for every row the dump read; refuses on read errors."""
    if dump.get("read_errors"):
        raise Refused("dump has read errors at rows %s" % dump["read_errors"])
    rows = {}
    for r in dump.get("rows", []):
        if r.get("raw") is None:
            raise Refused("row %d was not read" % r["row"])
        rows[r["row"]] = int(r["raw"], 16)
    for b in dump.get("blank_rows", []):  # hand-transcribed dumps list only used rows
        rows.setdefault(b, 0)
    missing = [i for i in range(FF_START, FF_END + 1) if i not in rows]
    if missing:
        raise Refused("dump does not cover rows %d-%d" % (missing[0], missing[-1]))
    return rows


def occupancy(rows):
    """Last occupied row; the used rows must be contiguous from FF_START."""
    used = [i for i in range(FF_START, FF_END + 1) if rows[i]]
    if not used:
        raise Refused("no FF records in the dump")
    last = used[-1]
    holes = [i for i in range(FF_START, last) if not rows[i]]
    if holes:
        raise Refused("blank rows inside the used range: %s" % holes)
    iff = [i for i in used if rows[i] & 0x20]
    if iff:
        raise Refused("rows with the IFF bit (bit 5) set: %s" % iff)
    return last


def fingerprint(rows, last):
    s = ",".join("0x%08X" % rows[i] for i in range(FF_START, last + 1))
    return hashlib.sha256(s.encode()).hexdigest()[:16]


def replay(rows, upto=FF_END):
    """Chains from the records in row order; the last record per block wins."""
    chains = {}
    for i in range(FF_START, upto + 1):
        v = rows[i]
        if v:
            chains.setdefault(v & 0x1F, {})[(v >> 6) & 0x3FF] = v >> 16
    return chains


def extract(chains, c, lo, hi):
    v = 0
    for b, d in chains.get(c, {}).items():
        v |= d << (16 * b)
    return (v >> lo) & ((1 << (hi - lo + 1)) - 1)


def field_plan(chains, fields, defects):
    """Records that set each field to its defect mask, merged per block."""
    desired = {c: dict(bm) for c, bm in chains.items()}
    allowed = {}
    for _, c, lo, hi, dname in fields:
        target = defects[dname]
        for p in range(lo, hi + 1):
            b, bit = divmod(p, 16)
            allowed.setdefault((c, b), 0)
            allowed[(c, b)] |= 1 << bit
            d = desired.setdefault(c, {})
            d[b] = (d.get(b, 0) & ~(1 << bit)) | (((target >> (p - lo)) & 1) << bit)
    out = []
    for c in sorted(desired):
        for b in sorted(desired[c]):
            old, new = chains.get(c, {}).get(b, 0), desired[c][b]
            if new != old:
                assert (old ^ new) & ~allowed[(c, b)] == 0, "bit outside a field"
                out.append((c, b, old, new))
    return out


def record(c, b, old, new, note=None):
    assert (c, b) not in FORBIDDEN, "device-ID block"
    r = {"chain": c, "block": b, "old_data": "0x%04X" % old, "new_data": "0x%04X" % new,
         "encoded": "0x%08X" % ((new << 16) | (b << 6) | c)}
    if note:
        r["note"] = note
    if new & ~old:
        r["sets_bits"] = "0x%04X" % (new & ~old)
    return r


def load_defects(path):
    regs = {r["name"]: int(r["value"], 16) for r in load_json(path)["registers"]}
    need = [f[4] for f in SM_HBM + NVLINK]
    missing = [n for n in need if n not in regs]
    if missing:  # never default an unknown defect mask to zero
        raise Refused("defects file lacks %s" % ", ".join(missing))
    return regs


def live_gpc_check(defects):
    """Refuse targets that leave an enabled GPC with all of its TPCs disabled."""
    gpc = defects["OPT_GPC_DEFECTIVE"]
    bad = [i for i in range(8) if not (gpc >> i) & 1 and
           defects["OPT_TPC_GPC%d_DEFECTIVE" % i] & 0xFF == 0xFF]
    if bad:
        raise Refused("target enables GPC %s with zero live TPCs (all TPCs defective); "
                      "illegal floorsweep" % ", ".join(map(str, bad)))


def derive(args):
    dump = load_json(args.dump)
    rows = load_rows(dump)
    last = occupancy(rows)
    chains = replay(rows)
    if "chains" in dump:
        listed = {int(c): {int(b): int(d, 16) for b, d in bm.items()}
                  for c, bm in dump["chains"].items()}
        if listed != chains:
            raise Refused("rows do not replay to the dump's chains")
    defects = load_defects(args.defects)
    live_gpc_check(defects)
    fp = fingerprint(rows, last)
    print("%s: rows %d-%d used, fingerprint %s" % (args.card, FF_START, last, fp))
    rc = chains.get(RECONFIG_BLOCK[0], {}).get(RECONFIG_BLOCK[1])
    if rc:
        print("info: chain %d block %d = 0x%04X (reported GPC3/4 RECONFIG word; not planned)"
              % (RECONFIG_BLOCK + (rc,)))

    plans = {}
    if "noop" in args.plans:
        plans["0_noop"] = {"mode": "noop", "records": [
            record(1, 7, chains[1][7], chains[1][7], "mechanism test, value unchanged")]}
    if "sm_hbm" in args.plans:
        plans["sm_hbm"] = {"mode": "sm_hbm",
                           "records": [record(*r) for r in field_plan(chains, SM_HBM, defects)],
                           "expect_fields": {f[0]: "0x%X" % defects[f[4]] for f in SM_HBM}}
    if "pcie" in args.plans:
        wrong = ["block %d is 0x%04X, not 0x%04X" % (b, chains[c].get(b, 0), old)
                 for c, b, old, _, _ in PCIE if chains[c].get(b, 0) != old]
        if wrong:
            print("SKIP pcie: %s (the proven values do not apply to this die)" % "; ".join(wrong))
        else:
            plans["pcie"] = {"mode": "pcie_gen3_gen4",
                             "records": [record(*p) for p in PCIE],
                             "expect_registers": PCIE_REGISTERS}
    if "nvlink" in args.plans:
        plans["nvlink"] = {"mode": "nvlink",
                           "records": [record(*r) for r in field_plan(chains, NVLINK, defects)],
                           "expect_fields": {f[0]: "0x%X" % defects[f[4]] for f in NVLINK}}

    # Assign rows in burn order and check the merged result.
    row = last + 1 + args.skip_rows
    iff = iff_window(dump)
    merged = {c: dict(bm) for c, bm in chains.items()}
    for key in PLAN_ORDER:
        plan = plans.get(key)
        if plan is None:
            continue
        if not plan["records"]:
            print("SKIP %s: already at target, nothing to burn" % key)
            del plans[key]
            continue
        for r in plan["records"]:
            if row > FF_END:
                raise Refused("out of blank rows")
            if iff and iff[0] <= row <= iff[1]:
                raise Refused("row %d is inside the IFF window %d-%d" % (row, iff[0], iff[1]))
            r["row"] = row
            row += 1
            merged.setdefault(r["chain"], {})[r["block"]] = int(r["new_data"], 16)
        plan.update(card=args.card, order=PLAN_ORDER.index(key),
                    source_dump=os.path.basename(args.dump),
                    source_defects=os.path.basename(args.defects),
                    baseline={"last_row": last, "fingerprint": fp},
                    unchanged_fields={n: "0x%X" % extract(chains, c, lo, hi)
                                      for n, c, lo, hi in UNCHANGED})
    for name, c, lo, hi, dname in SM_HBM + NVLINK:
        sel = "sm_hbm" if (name, c, lo, hi, dname) in SM_HBM else "nvlink"
        if sel not in plans:
            continue
        got, want = extract(merged, c, lo, hi), defects[dname]
        print("  %-22s 0x%-8X -> 0x%-8X %s" % (name, extract(chains, c, lo, hi), got,
                                               "OK" if got == want else "FAIL want 0x%X" % want))
        assert got == want
    for name, c, lo, hi in UNCHANGED:
        assert extract(merged, c, lo, hi) == extract(chains, c, lo, hi)
        print("  %-22s 0x%X unchanged" % (name, extract(chains, c, lo, hi)))

    os.makedirs(args.out_dir, exist_ok=True)
    for key, plan in plans.items():
        name = "%s_plan_%s.json" % (args.card, key)
        path = os.path.join(args.out_dir, name)
        if os.path.exists(path) and not args.force:
            raise Refused("%s exists (use --force to replace)" % path)
        with open(path, "w") as f:
            json.dump(plan, f, indent=2)
            f.write("\n")
        print("\n%s" % name)
        for i, r in enumerate(plan["records"]):
            print("  %-2d row %d = %s  chain %d block %-2d %s -> %s%s" % (
                i, r["row"], r["encoded"], r["chain"], r["block"], r["old_data"], r["new_data"],
                "  SETS %s" % r["sets_bits"] if "sets_bits" in r else ""))
    return 0


def load_plans(paths):
    plans = [(p, load_json(p)) for p in paths]
    bases = {json.dumps(pl.get("baseline"), sort_keys=True) for _, pl in plans}
    if len(bases) != 1 or not plans[0][1].get("baseline"):
        raise Refused("plans must come from one ffcard.py derive run (baseline differs or missing)")
    plans.sort(key=lambda x: x[1]["records"][0]["row"])
    return plans, plans[0][1]["baseline"]


def compare(dump, plans, base):
    """Per-record state against the plans. Returns (rows, burned, pending, problems)."""
    problems = []
    if dump.get("crc_status") != "0x55" or dump.get("controller_idle") is False:
        problems.append("CRC %s / idle %s (want 0x55 / True)" %
                        (dump.get("crc_status"), dump.get("controller_idle")))
    rows = load_rows(dump)
    fp = fingerprint(rows, base["last_row"])
    if fp != base["fingerprint"]:
        problems.append("rows %d-%d fingerprint %s, plan baseline %s: NOT the planned card/state"
                        % (FF_START, base["last_row"], fp, base["fingerprint"]))
        return rows, [], [], problems  # per-row comparison is meaningless on another card
    burned, pending, plan_rows = [], [], set()
    iff = iff_window(dump)
    for path, plan in plans:
        for i, r in enumerate(plan["records"]):
            got, want = rows[r["row"]], int(r["encoded"], 16)
            plan_rows.add(r["row"])
            if iff and iff[0] <= r["row"] <= iff[1]:
                problems.append("row %d is inside the IFF window %d-%d" % (r["row"], iff[0], iff[1]))
            item = (os.path.basename(path), i, r["row"], r["encoded"])
            if got == want:
                if pending:
                    problems.append("row %d burned after an unburned row %d" % (r["row"], pending[0][2]))
                burned.append(item)
            elif got == 0:
                pending.append(item)
            else:
                problems.append("row %d = 0x%08X, plan %s" % (r["row"], got, r["encoded"]))
    stray = [i for i in range(base["last_row"] + 1, FF_END + 1) if rows[i] and i not in plan_rows]
    if stray:
        problems.append("rows outside the plans are written: %s" % stray)
    return rows, burned, pending, problems


def check(args):
    plans, base = load_plans(args.plans)
    dump = load_json(args.dump)
    rows, burned, pending, problems = compare(dump, plans, base)
    problems += gate_problems(dump)
    if dump.get("gate", {}).get("FUSEOPT_PLM") not in (None, "0xFFFFFFFF"):
        print("note: FUSEOPT_PLM (privilege mask) = %s, armed cards report 0xFFFFFFFF"
              % dump["gate"]["FUSEOPT_PLM"])
    print("baseline rows %d-%d: %s" % (FF_START, base["last_row"],
                                       "match" if not any("fingerprint" in p for p in problems) else "DIFFER"))
    print("burned %d, pending %d" % (len(burned), len(pending)))
    for p in problems:
        print("STOP: %s" % p)
    if problems:
        return 1
    if pending:
        name, i, row, enc = pending[0]
        print("OK to burn. Next: --plan %s --index %d  (row %d = %s)" % (name, i, row, enc))
    else:
        print("All records already burned; nothing to do in this window.")
    return 0


def verify(args):
    plans, base = load_plans(args.plans)
    dump = load_json(args.dump)
    rows, burned, pending, problems = compare(dump, plans, base)
    for name, i, row, enc in pending:
        problems.append("not burned: %s index %d (row %d = %s)" % (name, i, row, enc))
    chains = replay(rows)
    fields = {f[0]: f for f in SM_HBM + NVLINK}
    for _, plan in plans:
        for name, want in plan.get("expect_fields", {}).items():
            _, c, lo, hi, _ = fields[name]
            got = extract(chains, c, lo, hi)
            print("  %-22s 0x%-8X %s" % (name, got, "OK" if got == int(want, 16) else "FAIL want " + want))
            if got != int(want, 16):
                problems.append("%s = 0x%X, want %s" % (name, got, want))
            shadow = dump.get("shadow", {}).get(name)
            if shadow is not None and int(shadow, 16) != int(want, 16):
                problems.append("shadow %s = %s, want %s" % (name, shadow, want))
    for name, c, lo, hi in UNCHANGED:
        want = int(plans[0][1]["unchanged_fields"][name], 16)
        got = extract(chains, c, lo, hi)
        print("  %-22s 0x%-8X %s" % (name, got, "unchanged" if got == want else "CHANGED"))
        if got != want:
            problems.append("%s changed: 0x%X, was 0x%X" % (name, got, want))
    if args.defects:
        regs = {r["name"]: int(r["value"], 16) for r in load_json(args.defects)["registers"]}
        for _, plan in plans:
            for name, want in plan.get("expect_fields", {}).items():
                dname = fields[name][4]
                if dname in regs and regs[dname] != int(want, 16):
                    problems.append("defect mask %s now 0x%X, planned for %s" % (dname, regs[dname], want))
    status = {k: v for k, v in dump.get("shadow", {}).items()
              if k.startswith("STATUS_OPT_TPC_GPC") and int(v, 16)}
    if status:
        print("note: %s nonzero (runtime TPC mask, not a fuse; may cost SMs)" %
              ", ".join("%s=%s" % kv for kv in sorted(status.items())))
        for line in tpc_residual(dump, load_json(args.defects) if args.defects else None):
            print("  " + line)
    rc = chains.get(RECONFIG_BLOCK[0], {}).get(RECONFIG_BLOCK[1])
    if rc:
        print("info: chain %d block %d = 0x%04X (reported GPC3/4 RECONFIG word; not planned)"
              % (RECONFIG_BLOCK + (rc,)))
    gfw = dump.get("gate", {}).get("GFW_BOOT")
    if gfw is not None and int(gfw, 16) != 0x3FF:
        print("note: GFW_BOOT = %s (0x3FF = clean POST). 0x1 alone is not proof of a wedge: "
              "check that FB trained and BAR0/fuse reads respond" % gfw)
    for _, plan in plans:
        if plan.get("expect_registers"):
            print("PCIe registers are not in the dump: run pcie_state.py (targets %s)" %
                  ", ".join("%s=%s" % kv for kv in plan["expect_registers"].items()))
    nxt = next((i for i in range(base["last_row"] + 1, FF_END + 1) if not rows[i]), None)
    print("first blank row: %s" % nxt)
    for p in problems:
        print("FAIL: %s" % p)
    print("VERIFY %s" % ("FAIL" if problems else "PASS"))
    return 1 if problems else 0


def tpc_residual(dump, defects):
    """STATUS = DISABLE | DEFECTIVE | CTRL_OPT | (RECONFIG & ~RECONFIG_OVR):
    the STATUS bits no fuse-side term explains are attributed to RECONFIG."""
    if not defects:
        return ["(pass --defects to split the runtime mask into its terms)"]
    regs = {r["name"]: int(r["value"], 16) for r in defects["registers"]}
    sh = dump.get("shadow", {})
    out = []
    for i in range(8):
        st = sh.get("STATUS_OPT_TPC_GPC%d" % i)
        dis = sh.get("OPT_TPC_DISABLE_GPC%d" % i)
        if st is None or dis is None or not int(st, 16):
            continue
        known = int(dis, 16) | regs.get("OPT_TPC_GPC%d_DEFECTIVE" % i, 0) | \
            regs.get("FUSE_CTRL_OPT_TPC_GPC%d" % i, 0)
        rest = int(st, 16) & ~known
        out.append("GPC%d STATUS %s: DISABLE|DEFECTIVE|CTRL_OPT 0x%X, unexplained 0x%X%s" % (
            i, st, known, rest, " (likely RECONFIG)" if rest else ""))
    return out


def fingerprint_cmd(args):
    rows = load_rows(load_json(args.dump))
    last = occupancy(rows)
    print("rows %d-%d fingerprint %s  (row %d = 0x%08X)" % (
        FF_START, last, fingerprint(rows, last), last, rows[last]))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("derive", help="write per-card burn plans")
    p.add_argument("--card", required=True, help="name used in the plan file names")
    p.add_argument("--dump", required=True, help="stock ff_dump.py JSON")
    p.add_argument("--defects", required=True, help="stock read_defects.py JSON")
    p.add_argument("--out-dir", required=True)
    p.add_argument("--plans", nargs="+", default=["noop", "sm_hbm", "pcie", "nvlink"],
                   choices=["noop", "sm_hbm", "pcie", "nvlink"])
    p.add_argument("--skip-rows", type=int, default=0,
                   help="blank rows to leave before the first record (default 0)")
    p.add_argument("--force", action="store_true", help="replace existing plan files")
    p.set_defaults(fn=derive)
    p = sub.add_parser("check", help="in-window check before burning")
    p.add_argument("--dump", required=True, help="fresh ff_dump.py JSON from this window")
    p.add_argument("plans", nargs="+")
    p.set_defaults(fn=check)
    p = sub.add_parser("verify", help="post-burn verification after a cold boot")
    p.add_argument("--dump", required=True, help="ff_dump.py JSON after the cold boot")
    p.add_argument("--defects", help="read_defects.py JSON after the cold boot")
    p.add_argument("plans", nargs="+")
    p.set_defaults(fn=verify)
    p = sub.add_parser("fingerprint", help="hash of the occupied rows")
    p.add_argument("--dump", required=True)
    p.set_defaults(fn=fingerprint_cmd)
    args = ap.parse_args(argv)
    try:
        return args.fn(args)
    except Refused as e:
        print("REFUSED: %s" % e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
