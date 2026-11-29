#!/usr/bin/env python3
# Makes plugin/game_patterns.h: a byte pattern for every game function, code site and game
# global the plugin uses, so it can find them on game and D2RLoader builds other than the one it
# was written against.
#
#   python3 -I tools/make_patterns.py <1.3.1 game dump> [<other dump> ...]
#
# The dumps are memory-layout images of the running game (file offset == RVA), made with
# Claude Help/tools/dump_image_linux.py. The first one is the reference (image 6ab3782c, D2R
# 3.4.95041 under D2RLoader 1.3.1): the plugin's known addresses are in it. Every other dump given
# is a check: each pattern must be found exactly once there too, or the tool stops.
#
# A pattern is the site's own instructions, decoded with GNU objdump, with these bytes masked
# (left out of the compare): the distance of a call or jump that leaves the pattern (it changes
# whenever code around it moves, and whenever D2RLoader moves its stub table) and the distance of
# every rip-relative data reference. Everything else stays literal, struct offsets included, so a
# changed layout makes the pattern fail instead of matching wrongly. It starts at the site and
# grows (whole instructions, inside the site's function) until it is unique in the game's code.
import os, re, struct, subprocess, sys, tempfile

DUMPS = sys.argv[1:]
if not DUMPS:
    sys.exit("usage: make_patterns.py <1.3.1 dump> [<check dump> ...]")
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, '..', 'game_patterns.h')

# (name, known RVA, kind)
#   func  - a function: the pattern starts at its entry; another plugin's inline hook at the entry
#           is accepted (the plugin only calls it)
#   hook  - a function the plugin hooks itself: its entry must be the original bytes
#   site  - an instruction inside a function: the pattern covers the instructions around it
#   data  - a game global: found through an instruction that reads or writes it
#   stub  - a D2RLoader stub (jmp [slot] into D2RCore): found through the game's own call to it
SITES = [
    ("IterPlayers", 0x490d00, "func"), ("UnitRoom", 0x34b440, "func"), ("UnitPos", 0x34a040, "func"),
    ("FindUnit", 0x48fe80, "func"), ("RoomAt", 0x38dfb0, "func"), ("RoomLevel", 0x2efc10, "func"),
    ("Spawn", 0x492cf0, "func"), ("Kill", 0x44db20, "func"), ("GetStat", 0x2f5020, "func"),
    ("SetStat", 0x2f7d10, "func"), ("MissileCreate", 0x5371a0, "func"), ("PlayerClient", 0x48fde0, "func"),
    ("SendMissile", 0x537bc0, "func"), ("CastId", 0x3e2b64c, "stub"), ("UnitOwner", 0x4a53c0, "func"),
    ("UnitDistance", 0x596720, "func"), ("UnitDirection", 0x348650, "func"), ("DetachUnit", 0x4a5800, "func"),
    ("RoomForget", 0x2ef4d0, "func"), ("RemoveUnit", 0x48faa0, "func"),
    ("Frame", 0x406550, "hook"), ("NearestTarget", 0x595f80, "hook"), ("MonsterTarget", 0x595750, "hook"),
    ("WeatherStart", 0x7cb830, "func"), ("WeatherUpdate", 0x7cb6b0, "func"), ("WeatherStop", 0x7cba70, "func"),
    ("SpawnEffect", 0xe37040, "func"), ("QueueJob", 0x912ae0, "func"), ("Renderer", 0xe21140, "func"),
    ("Blend", 0xf58c40, "hook"), ("SetTime", 0xf5b190, "func"), ("OverrideRead", 0x7cd8fe, "site"),
    ("RendererPointer", 0x34f6480, "data"), ("WeatherHub", 0x2a9aef0, "data"), ("EntityWorld", 0x2677170, "data"),
    ("TransformType", 0x2a978dc, "data"), ("PlayerBuckets", 0x2a23910, "data"),
    ("SoundChannels", 0x246ca30, "data"),
]
MIN_LEN, MAX_LEN = 24, 160
# A function the plugin hooks gets a longer pattern than the shortest unique one: into its body,
# so that if the function itself is rewritten by a patch a different function with the same
# opening cannot become the match. It grows while every dump given still has it exactly once
# (a check dump whose code differs further in stops the growth there).
HOOK_LEN = 64


class Image:
    def __init__(s, path):
        s.path = path
        s.b = open(path, 'rb').read()
        pe = struct.unpack_from('<I', s.b, 0x3c)[0]
        n = struct.unpack_from('<H', s.b, pe + 6)[0]
        osz = struct.unpack_from('<H', s.b, pe + 20)[0]
        opt = pe + 24
        s.stamp = struct.unpack_from('<I', s.b, pe + 8)[0]
        pdr, pds = struct.unpack_from('<II', s.b, opt + 112 + 3 * 8)
        s.text = None
        for i in range(n):
            o = opt + osz + 40 * i
            if s.b[o:o + 8].rstrip(b'\0') == b'.text':
                vs, va = struct.unpack_from('<II', s.b, o + 8)
                s.text = (va, va + vs)
        s.funcs = sorted(struct.unpack_from('<II', s.b, pdr + i) for i in range(0, pds - 11, 12))
        s.starts = [f[0] for f in s.funcs]

    def func_of(s, rva):
        import bisect
        i = bisect.bisect_right(s.starts, rva) - 1
        if i >= 0 and s.funcs[i][0] <= rva < s.funcs[i][1]:
            # chained unwind entries split one function: join neighbours that touch
            b, e = s.funcs[i]
            j = i
            while j + 1 < len(s.funcs) and s.funcs[j + 1][0] == e:
                j += 1
                e = s.funcs[j][1]
            while i > 0 and s.funcs[i - 1][1] == b:
                i -= 1
                b = s.funcs[i][0]
            return b, e
        return None

    def i32(s, rva): return struct.unpack_from('<i', s.b, rva)[0]


def decode(img, start, end):
    """[(rva, bytes, text)] for start..end, via GNU objdump on the raw image."""
    out = subprocess.run(['objdump', '-D', '-b', 'binary', '-m', 'i386:x86-64', '-M', 'intel', '--insn-width=16',
                          '--start-address=%d' % start, '--stop-address=%d' % end, img.path],
                         capture_output=True, text=True, check=True).stdout
    insns = []
    for line in out.splitlines():
        m = re.match(r'\s*([0-9a-f]+):\t((?:[0-9a-f]{2} )+)\s*\t?(.*)$', line)
        if m:
            insns.append((int(m.group(1), 16), bytes.fromhex(m.group(2).replace(' ', '')), m.group(3).strip()))
    return insns


def masks_for(insn, lo, hi):
    """Offsets (within the instruction) to leave out of the compare."""
    rva, raw, text = insn
    end = rva + len(raw)
    out = set()
    op = raw[0]
    k = 1 if op in (0x40, 0x41, 0x48, 0x49, 0x4c, 0x4d, 0x66, 0xf2, 0xf3) and len(raw) > 1 else 0
    # relative branches
    if raw[k] in (0xe8, 0xe9) and len(raw) - k == 5:
        t = end + struct.unpack('<i', raw[k + 1:k + 5])[0]
        if not (lo <= t < hi):
            out.update(range(k + 1, k + 5))
    elif raw[k] == 0x0f and len(raw) - k == 6 and 0x80 <= raw[k + 1] <= 0x8f:
        t = end + struct.unpack('<i', raw[k + 2:k + 6])[0]
        if not (lo <= t < hi):
            out.update(range(k + 2, k + 6))
    elif (raw[k] == 0xeb or 0x70 <= raw[k] <= 0x7f) and len(raw) - k == 2:
        t = end + struct.unpack('<b', raw[k + 1:k + 2])[0]
        if not (lo <= t < hi):
            out.add(k + 1)
    # rip-relative operands
    m = re.search(r'#\s*0x([0-9a-f]+)', text)
    if 'rip' in text and m:
        disp = int(m.group(1), 16) - end
        d = struct.pack('<i', disp)
        p = raw.rfind(d)
        if p < 0:
            raise SystemExit("rip displacement not found in %x %s %s" % (rva, raw.hex(), text))
        out.update(range(p, p + 4))
    return out


def build(img, insns, lo, hi):
    """(bytes, mask) for a run of instructions; mask byte 1 = compare."""
    data, mask = bytearray(), bytearray()
    for ins in insns:
        ms = masks_for(ins, lo, hi)
        for i, c in enumerate(ins[1]):
            data.append(c)
            mask.append(0 if i in ms else 1)
    return bytes(data), bytes(mask)


def hooked_prefix(img, s, hooks):
    """Bytes at s that another plugin's inline hook replaced, or 0: jmp rel32 (5) / jmp [rip+0] abs (14)."""
    if not hooks:
        return 0
    if img.b[s] == 0xe9:
        return hooks[0]
    if img.b[s:s + 6] == b'\xff\x25\0\0\0\0':
        return hooks[1]
    return 0


def find_all(img, data, mask, limit=3, hooks=None):
    """Every RVA in .text where the masked pattern matches (stops after `limit`). With hooks =
    (5-byte boundary, 14-byte boundary), a function whose entry another plugin hooked matches too:
    the rest must match, the entry is either the original bytes or a hook's jmp."""
    orig = mask
    if hooks:
        mask = bytes(0 if i < hooks[1] else m for i, m in enumerate(mask))
    # anchor on the longest run of compared bytes
    best, cur, start = (0, 0), 0, 0
    for i, m in enumerate(mask + b'\0'):
        if m:
            if cur == 0:
                start = i
            cur += 1
        else:
            if cur > best[1]:
                best = (start, cur)
            cur = 0
    a, n = best
    anchor = data[a:a + n]
    lo, hi = img.text
    hits, p = [], img.b.find(anchor, lo, hi)
    while p >= 0 and len(hits) < limit:
        s = p - a
        if all(mask[i] == 0 or img.b[s + i] == data[i] for i in range(len(data))):
            if hooks:
                skip = hooked_prefix(img, s, hooks)
                if not all(m0 == 0 or img.b[s + i] == data[i] for i, m0 in enumerate(orig[:hooks[1]]) if i >= skip):
                    p = img.b.find(anchor, p + 1, hi)
                    continue
            hits.append(s)
        p = img.b.find(anchor, p + 1, hi)
    return hits


def pattern_at(img, rva, kind):
    """Smallest unique pattern for a func / site at rva. Returns (data, mask, offset of rva in it)."""
    hookable = kind == 'func'
    if kind == 'hook':
        kind = 'func'
    f = img.func_of(rva)
    if f is None:
        if kind != 'func':
            raise SystemExit("%x: no function entry (pdata) covers it" % rva)
        # a leaf function (no unwind entry): from its entry up to a ret followed by int3 padding
        insns = decode(img, rva, rva + MAX_LEN)
        for i, x in enumerate(insns):
            end = x[0] + len(x[1])
            if x[2].startswith('ret') and img.b[end] == 0xcc:
                insns = insns[:i + 1]
                break
        fb, fe = rva, insns[-1][0] + len(insns[-1][1])
    else:
        fb, fe = f
        insns = decode(img, fb, fe)
    idx = [i for i, x in enumerate(insns) if x[0] == rva]
    if not idx:
        raise SystemExit("%x: not on an instruction boundary of function %x" % (rva, fb))
    i0 = idx[0]
    hooks = None
    if hookable:
        ends = [x[0] + len(x[1]) - rva for x in insns[i0:]]
        hooks = (next(e for e in ends if e >= 5), next(e for e in ends if e >= 14))
    first, last = i0, i0  # instruction range [first, last]
    # a site keeps a few instructions before it for context; a function starts at its entry
    if kind == 'site':
        first = max(0, i0 - 3)
    while True:
        run = insns[first:last + 1]
        lo, hi = run[0][0], run[-1][0] + len(run[-1][1])
        data, mask = build(img, run, lo, hi)
        if len(data) >= MIN_LEN + (hooks[1] if hooks else 0) and sum(mask) >= 16 + (hooks[1] if hooks else 0):
            hits = find_all(img, data, mask, hooks=hooks)
            if hits == [lo]:
                return data, mask, rva - lo, hooks
        if hi - lo >= MAX_LEN:
            raise SystemExit("%x: no unique pattern within %d bytes (hits %s)" % (rva, MAX_LEN, [hex(h) for h in find_all(img, data, mask, hooks=hooks)]))
        if last + 1 < len(insns):
            last += 1
        elif first > 0:
            first -= 1
        else:
            raise SystemExit("%x: function %x-%x too small for a unique pattern" % (rva, fb, fe))


def grow_hook(ref, checks, rva, data, mask, hooks):
    """A hooked function's pattern, grown instruction by instruction from its entry toward
    HOOK_LEN while it stays unique in the reference and in every check dump."""
    f = ref.func_of(rva)
    if f is None:
        return data, mask
    insns = [x for x in decode(ref, rva, min(f[1], rva + MAX_LEN))]
    best = (data, mask)
    used = 0
    for n in range(1, len(insns) + 1):
        run = insns[:n]
        lo, hi = run[0][0], run[-1][0] + len(run[-1][1])
        d, m = build(ref, run, lo, hi)
        if len(d) <= len(best[0]):
            continue
        if find_all(ref, d, m, hooks=hooks) != [lo] or any(len(find_all(img, d, m, hooks=hooks)) != 1 for img in checks):
            break
        best = (d, m)
        if len(d) >= HOOK_LEN:
            break
    return best


def data_refs(img, targets):
    """{target: [(insn_end_rva, disp_rva)]} - rip-relative references in .text (any imm size)."""
    lo, hi = img.text
    want = {}
    for t in targets:
        for imm in (0, 1, 2, 4):
            want.setdefault(t, set()).add(imm)
    out = {t: [] for t in targets}
    b = img.b
    for align in range(4):
        start = lo + align
        n = (hi - start) // 4
        vals = struct.unpack_from('<%di' % n, b, start)
        for k, d in enumerate(vals):
            p = start + 4 * k
            base = p + 4 + d
            for t in targets:
                diff = t - base
                if 0 <= diff <= 4 and diff in want[t]:
                    out[t].append((p + 4 + diff, p))
    return out


def main():
    imgs = [Image(p) for p in DUMPS]
    ref = imgs[0]
    print("reference %s stamp %08x .text %x-%x, %d functions" % (os.path.basename(ref.path), ref.stamp, ref.text[0], ref.text[1], len(ref.funcs)))
    results = []
    datas = [s for s in SITES if s[2] == 'data']
    refs = data_refs(ref, [s[1] for s in datas]) if datas else {}
    for name, rva, kind in SITES:
        if kind in ('func', 'site', 'hook'):
            data, mask, off, hooks = pattern_at(ref, rva, kind)
            if kind == 'hook':
                data, mask = grow_hook(ref, imgs[1:], rva, data, mask, hooks)
            results.append(dict(name=name, kind=kind, rva=rva, data=data, mask=mask, site=off, disp=-1, end=-1, hooks=hooks))
        elif kind == 'stub':
            # the game's direct calls to the stub; use the first whose call site gives a unique pattern
            hits = []
            p = ref.b.find(b'\xe8', ref.text[0], ref.text[1])
            while p >= 0:
                if p + 5 + ref.i32(p + 1) == rva:
                    hits.append(p)
                p = ref.b.find(b'\xe8', p + 1, ref.text[1])
            if not hits:
                raise SystemExit("%s: no game call to the stub %x" % (name, rva))
            done = None
            for c in hits:
                try:
                    data, mask, off, _ = pattern_at(ref, c, 'site')
                    done = (c, data, mask, off)
                    break
                except SystemExit as e:
                    print("  %s: call at %x: %s" % (name, c, e))
            if done is None:
                raise SystemExit("%s: no call site with a unique pattern" % name)
            c, data, mask, off = done
            # the pattern locates the call; the stub is the call's target
            results.append(dict(name=name, kind=kind, rva=rva, data=data, mask=mask, site=off, disp=off + 1, end=off + 5, callsite=c))
        elif kind == 'data':
            cands = refs[rva]
            if not cands:
                raise SystemExit("%s: no rip-relative reference to %x" % (name, rva))
            done = None
            for end, dp in cands:
                f = ref.func_of(dp)
                if f is None:
                    continue
                ins = [x for x in decode(ref, f[0], f[1]) if x[0] <= dp < x[0] + len(x[1])]
                if not ins or ins[0][0] + len(ins[0][1]) != end:
                    continue
                try:
                    data, mask, off, _ = pattern_at(ref, ins[0][0], 'site')
                except SystemExit:
                    continue
                done = (ins[0][0], data, mask, off, dp - ins[0][0], end - ins[0][0])
                break
            if done is None:
                raise SystemExit("%s: no reference with a unique pattern (%d references)" % (name, len(cands)))
            at, data, mask, off, dpo, eo = done
            results.append(dict(name=name, kind=kind, rva=rva, data=data, mask=mask, site=off, disp=off + dpo, end=off + eo, refsite=at))
        r = results[-1]
        where = r.get('callsite', r.get('refsite', rva)) - r['site']
        print("  %-16s %-4s %8x  pattern %3d bytes (%3d compared) at %x" % (name, kind, rva, len(r['data']), sum(r['mask']), where))
    # checks: every other dump must have each pattern exactly once
    bad = 0
    for img in imgs[1:]:
        print("check %s stamp %08x" % (os.path.basename(img.path), img.stamp))
        for r in results:
            start_ref = r.get('callsite', r.get('refsite', r['rva'])) - r['site']
            hits = find_all(img, r['data'], r['mask'], hooks=r.get('hooks'))
            if len(hits) != 1:
                print("  FAIL %-16s %d matches %s" % (r['name'], len(hits), [hex(h) for h in hits]))
                bad += 1
                continue
            s = hits[0]
            if r['kind'] in ('func', 'site', 'hook'):
                got = s + r['site']
            else:
                got = s + r['end'] + img.i32(s + r['disp'])
            note = "" if s == start_ref else " (moved from %x)" % start_ref
            if hooked_prefix(img, s, r.get('hooks')):
                note += " (entry hooked by another plugin)"
            extra = ""
            if r['kind'] == 'stub':
                extra = " stub bytes %s" % img.b[got:got + 2].hex()
                if img.b[got:got + 2] != b'\xff\x25':
                    print("  FAIL %-16s call target %x is not a jmp [slot]" % (r['name'], got)); bad += 1; continue
            print("  ok   %-16s -> %x%s%s" % (r['name'], got, note, extra))
    if bad:
        raise SystemExit("%d patterns failed a check dump - not written" % bad)
    write(results, ref)


def rarest_anchor(img, r):
    """Offset of the 4 compared bytes (outside a hookable entry) that occur least often in .text."""
    lo = r['hooks'][1] if r.get('hooks') else 0
    best = None
    for i in range(lo, len(r['data']) - 3):
        if all(r['mask'][i:i + 4]):
            n = img.b.count(r['data'][i:i + 4], img.text[0], img.text[1])
            if best is None or n < best[1]:
                best = (i, n)
    if best is None:
        raise SystemExit("%s: no 4 compared bytes in a row to search by" % r['name'])
    return best


def write(results, ref):
    L = ["// Generated by tools/make_patterns.py - do not edit. Reference: game image %08x (D2R 3.4.95041," % ref.stamp,
         "// D2RLoader 1.3.1). Each site is found by its bytes: first at its known address, else by a search",
         "// of the game's code; mask 0 = byte left out (call distances, data references).",
         "#pragma once", "#include <cstdint>", "",
         "namespace game_patterns {", "",
         "enum class Kind : uint8_t { Function, Site, Data, Stub };",
         "struct Pattern {",
         "\tconst char*    name;",
         "\tKind           kind;",
         "\tuint32_t       knownRva; // where the pattern starts in the reference image",
         "\tuint32_t       target;   // the address the plugin wants, in the reference image",
         "\tuint16_t       size;",
         "\tint16_t        site;     // Function/Site: offset of the address the plugin wants",
         "\tint16_t        disp;     // Data/Stub: offset of the rel32 / disp32 that points at it (-1: none)",
         "\tint16_t        end;      // Data/Stub: offset of the end of that instruction",
         "\tint16_t        anchor;   // the 4 compared bytes the search looks for (the rarest in the reference)",
         "\tuint8_t        hook5;    // Function: whole instructions covering 5 / 14 bytes from the entry - another",
         "\tuint8_t        hook14;   //   plugin's jmp rel32 / jmp [rip] hook may stand there instead (0: not a function)",
         "\tconst uint8_t* bytes;",
         "\tconst uint8_t* mask;",
         "};", ""]
    for r in results:
        L.append("inline constexpr uint8_t k%sBytes[] = {%s};" % (r['name'], ", ".join("0x%02x" % c for c in r['data'])))
        L.append("inline constexpr uint8_t k%sMask[]  = {%s};" % (r['name'], ", ".join(str(c) for c in r['mask'])))
    L += ["", "enum Id : int {"] + ["\t%s," % r['name'] for r in results] + ["\tCount", "};", "",
          "inline constexpr Pattern kPatterns[Count] = {"]
    kinds = {'func': 'Function', 'hook': 'Function', 'site': 'Site', 'data': 'Data', 'stub': 'Stub'}
    for r in results:
        start = r.get('callsite', r.get('refsite', r['rva'])) - r['site']
        h = r.get('hooks') or (0, 0)
        anc, n = rarest_anchor(ref, r)
        print("  %-16s search key at +%d (%d times in the reference)" % (r['name'], anc, n))
        L.append("\t{\"%s\", Kind::%s, 0x%x, 0x%x, %d, %d, %d, %d, %d, %d, %d, k%sBytes, k%sMask}," % (r['name'], kinds[r['kind']], start, r['rva'], len(r['data']), r['site'],
                                                                              r['disp'], r['end'], anc, h[0], h[1], r['name'], r['name']))
    L += ["};", "", "} // namespace game_patterns", ""]
    open(OUT, 'w').write("\n".join(L))
    print("wrote", os.path.normpath(OUT), len(results), "patterns")


main()
