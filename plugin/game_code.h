// Finds the game functions, code sites and globals the plugin uses by their bytes (patterns in
// game_patterns.h, made by tools/make_patterns.py), so the plugin works on any game or D2RLoader
// build where that code is unchanged - not only the one it was written against.
//
// Each pattern is first compared at its known address (no cost when nothing moved). The ones that
// don't match there are searched for in the game's code in one pass. A pattern found zero or more
// than one time is "missing": the plugin leaves the feature that needs it off and logs its name.
// A pattern never matches wrongly because of moved code: call distances and data references are
// left out of the compare, everything else (struct offsets included) must be equal.
#pragma once

#include "game_patterns.h"

#include <windows.h>

#include <cstdint>
#include <cstring>

namespace game_code {

using game_patterns::Count;
using game_patterns::Kind;
using game_patterns::kPatterns;
using game_patterns::Pattern;

enum class How : uint8_t { Missing, Known, Searched, Ambiguous };

struct Result {
	uintptr_t address = 0; // what the plugin uses (absolute)
	How       how     = How::Missing;
	bool      hooked  = false; // another plugin's inline hook stands at the function's entry
};

struct Results {
	Result   item[Count];
	uint32_t imageStamp = 0;
	int      known = 0, searched = 0, missing = 0;
	double   searchMs   = 0;
	bool     ok(int id) const { return item[id].how == How::Known || item[id].how == How::Searched; }
	uintptr_t at(int id) const { return item[id].address; }
};

struct Range {
	uintptr_t begin = 0, end = 0;
};

// The readable part of [begin, end) as committed, readable regions (the loader may protect some).
inline bool Readable(uintptr_t at, size_t size) {
	while (size > 0) {
		MEMORY_BASIC_INFORMATION info {};
		if (VirtualQuery(reinterpret_cast<const void*>(at), &info, sizeof(info)) == 0 || info.State != MEM_COMMIT || (info.Protect & (PAGE_NOACCESS | PAGE_GUARD)) != 0) {
			return false;
		}
		const uintptr_t regionEnd = reinterpret_cast<uintptr_t>(info.BaseAddress) + info.RegionSize;
		const size_t    here      = regionEnd - at < size ? regionEnd - at : size;
		at += here;
		size -= here;
	}
	return true;
}

inline Range TextOf(uintptr_t base) {
	const auto* dos = reinterpret_cast<const IMAGE_DOS_HEADER*>(base);
	const auto* nt  = reinterpret_cast<const IMAGE_NT_HEADERS64*>(base + static_cast<uintptr_t>(dos->e_lfanew));
	const auto* sec = IMAGE_FIRST_SECTION(nt);
	for (unsigned i = 0; i < nt->FileHeader.NumberOfSections; ++i) {
		if (memcmp(sec[i].Name, ".text", 6) == 0) {
			return { base + sec[i].VirtualAddress, base + sec[i].VirtualAddress + sec[i].Misc.VirtualSize };
		}
	}
	return {};
}

// Bytes at `s` that another plugin's inline hook replaced: jmp rel32 / jmp [rip+0] + address.
inline int HookedPrefix(const uint8_t* s, const Pattern& p) {
	if (p.kind != Kind::Function || p.hook5 == 0) {
		return 0;
	}
	if (s[0] == 0xe9) {
		return p.hook5;
	}
	if (s[0] == 0xff && s[1] == 0x25 && s[2] == 0 && s[3] == 0 && s[4] == 0 && s[5] == 0) {
		return p.hook14;
	}
	return 0;
}

// s must be readable for p.size bytes.
inline bool MatchAt(const uint8_t* s, const Pattern& p, bool* hooked) {
	const int skip = HookedPrefix(s, p);
	for (int i = skip; i < p.size; ++i) {
		if (p.mask[i] != 0 && s[i] != p.bytes[i]) {
			return false;
		}
	}
	if (hooked != nullptr) {
		*hooked = skip != 0;
	}
	return true;
}

// The address the plugin wants, from where the pattern starts.
inline bool AddressOf(uintptr_t start, const Pattern& p, uintptr_t* out) {
	if (p.kind == Kind::Function || p.kind == Kind::Site) {
		*out = start + static_cast<uintptr_t>(p.site);
		return true;
	}
	int32_t rel;
	memcpy(&rel, reinterpret_cast<const void*>(start + static_cast<uintptr_t>(p.disp)), 4);
	const uintptr_t target = start + static_cast<uintptr_t>(p.end) + static_cast<intptr_t>(rel);
	if (p.kind == Kind::Stub) {
		// a D2RLoader stub: jmp [rip+slot]
		if (!Readable(target, 6)) {
			return false;
		}
		const auto* t = reinterpret_cast<const uint8_t*>(target);
		if (t[0] != 0xff || t[1] != 0x25) {
			return false;
		}
	}
	*out = target;
	return true;
}

inline Results Resolve(uintptr_t base) {
	Results r;
	const auto* dos = reinterpret_cast<const IMAGE_DOS_HEADER*>(base);
	r.imageStamp    = reinterpret_cast<const IMAGE_NT_HEADERS64*>(base + static_cast<uintptr_t>(dos->e_lfanew))->FileHeader.TimeDateStamp;
	const Range text = TextOf(base);
	int         pending[Count];
	int         pendingCount = 0;
	for (int id = 0; id < Count; ++id) {
		const Pattern&  p     = kPatterns[id];
		const uintptr_t start = base + p.knownRva;
		bool            hooked = false;
		uintptr_t       address = 0;
		if (start >= text.begin && start + p.size <= text.end && Readable(start, p.size) && MatchAt(reinterpret_cast<const uint8_t*>(start), p, &hooked)
			&& AddressOf(start, p, &address)) {
			r.item[id] = { address, How::Known, hooked };
			++r.known;
		} else {
			pending[pendingCount++] = id;
		}
	}
	if (pendingCount == 0 || text.begin == 0) {
		r.missing = pendingCount;
		return r;
	}

	// One pass over the game's code for every pattern still missing: a 4-byte key from each
	// pattern's anchor in a small table, then the full compare where a key matches.
	LARGE_INTEGER frequency {}, from {}, to {};
	QueryPerformanceFrequency(&frequency);
	QueryPerformanceCounter(&from);
	struct Want {
		int       id, anchor;
		uint32_t  key;
		int       found;
		uintptr_t start;
		bool      hooked;
	};
	Want want[Count];
	int  wants = 0;
	constexpr int kSlots = 256; // keys hashed into this many slots, -1 = empty, chained by index
	int           slot[kSlots];
	int           next[Count];
	for (int& s : slot) {
		s = -1;
	}
	for (int k = 0; k < pendingCount; ++k) {
		const Pattern& p = kPatterns[pending[k]];
		const int at = p.anchor;
		if (at < 0 || at + 4 > p.size) {
			continue; // not searchable: stays missing
		}
		Want& w = want[wants];
		w       = { pending[k], at, 0, 0, 0, false };
		memcpy(&w.key, p.bytes + at, 4);
		const int h = static_cast<int>((w.key * 2654435761u) >> 24) & (kSlots - 1);
		next[wants] = slot[h];
		slot[h]     = wants;
		++wants;
	}
	// readable regions of .text, one at a time
	uintptr_t at = text.begin;
	while (at < text.end && wants > 0) {
		MEMORY_BASIC_INFORMATION info {};
		if (VirtualQuery(reinterpret_cast<const void*>(at), &info, sizeof(info)) == 0) {
			break;
		}
		uintptr_t regionEnd = reinterpret_cast<uintptr_t>(info.BaseAddress) + info.RegionSize;
		if (regionEnd > text.end) {
			regionEnd = text.end;
		}
		if (info.State == MEM_COMMIT && (info.Protect & (PAGE_NOACCESS | PAGE_GUARD)) == 0 && regionEnd - at >= 4) {
			const auto* region = reinterpret_cast<const uint8_t*>(at);
			const size_t n     = regionEnd - at - 3;
			for (size_t i = 0; i < n; ++i) {
				uint32_t key;
				memcpy(&key, region + i, 4);
				for (int w = slot[static_cast<int>((key * 2654435761u) >> 24) & (kSlots - 1)]; w >= 0; w = next[w]) {
					if (want[w].key != key || want[w].found > 1) {
						continue;
					}
					const Pattern&  p     = kPatterns[want[w].id];
					const uintptr_t start = at + i - static_cast<uintptr_t>(want[w].anchor);
					bool            hooked = false;
					const bool inRegion = start >= at && start + p.size <= regionEnd;
					if (start < text.begin || start + p.size > text.end || (!inRegion && !Readable(start, p.size))
						|| !MatchAt(reinterpret_cast<const uint8_t*>(start), p, &hooked)) {
						continue;
					}
					if (++want[w].found == 1) {
						want[w].start  = start;
						want[w].hooked = hooked;
					}
				}
			}
		}
		at = regionEnd;
	}
	for (int w = 0; w < wants; ++w) {
		const Pattern& p       = kPatterns[want[w].id];
		uintptr_t      address = 0;
		if (want[w].found == 1 && AddressOf(want[w].start, p, &address)) {
			r.item[want[w].id] = { address, How::Searched, want[w].hooked };
			++r.searched;
		} else if (want[w].found > 1) {
			r.item[want[w].id].how = How::Ambiguous;
		}
	}
	r.missing = Count - r.known - r.searched;
	QueryPerformanceCounter(&to);
	r.searchMs = frequency.QuadPart > 0 ? static_cast<double>(to.QuadPart - from.QuadPart) * 1000.0 / static_cast<double>(frequency.QuadPart) : 0.0;
	return r;
}

} // namespace game_code
