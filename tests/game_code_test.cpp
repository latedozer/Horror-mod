// Wine test of game_code.h: each game dump given (memory layout, file offset == RVA) is loaded as a
// fake game image and resolved. The first dump is also shifted by 0x40 bytes (everything after the
// headers), so no pattern is at its known address and every one must be found by the search, at
// its known place + 0x40. Prints how each was found.
//   x86_64-w64-mingw32-g++ -std=c++20 -O2 -static -o plugin/build/game_code_test.exe tests/game_code_test.cpp
//   wine plugin/build/game_code_test.exe <1.3.1 dump> [<other dump>...]
#include "../plugin/game_code.h"
#include <cstdio>
#include <vector>

static uint8_t* Load(const char* path, size_t* size, size_t shift) {
	FILE* f = fopen(path, "rb");
	if (!f) return nullptr;
	fseek(f, 0, SEEK_END); *size = ftell(f); fseek(f, 0, SEEK_SET);
	auto* m = static_cast<uint8_t*>(VirtualAlloc(nullptr, *size + 0x1000, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE));
	std::vector<uint8_t> buf(*size);
	fread(buf.data(), 1, *size, f); fclose(f);
	memcpy(m, buf.data(), 0x1000);                                // headers stay
	memcpy(m + 0x1000 + shift, buf.data() + 0x1000, *size - 0x1000); // the rest moves
	return m;
}

static int Run(const char* path, size_t shift, const game_code::Results* ref) {
	size_t size = 0;
	uint8_t* m = Load(path, &size, shift);
	if (!m) { printf("cannot read %s\n", path); return 1; }
	const auto r = game_code::Resolve(reinterpret_cast<uintptr_t>(m));
	printf("%s shift %zx: stamp %08x, %d known, %d searched, %d missing, search %.0f ms\n", path, shift, r.imageStamp, r.known, r.searched, r.missing, r.searchMs);
	int bad = r.missing;
	for (int id = 0; id < game_code::Count; ++id) {
		const auto& it = r.item[id];
		const uintptr_t rva = it.address - reinterpret_cast<uintptr_t>(m);
		const char* how = it.how == game_code::How::Known ? "known" : it.how == game_code::How::Searched ? "searched" : it.how == game_code::How::Ambiguous ? "AMBIGUOUS" : "MISSING";
		bool wrong = false;
		if (ref != nullptr && r.ok(id)) {
			const uintptr_t want = ref->item[id].address - 0 + shift; // ref addresses are relative (stored as rva below)
			// a D2RLoader stub is expected to move with the loader: only the shifted copy must match
			wrong = rva != want && !(game_patterns::kPatterns[id].kind == game_patterns::Kind::Stub && shift == 0);
		}
		if (!r.ok(id) || wrong || it.hooked || ref == nullptr)
			printf("  %-16s %-9s +%x%s%s\n", game_patterns::kPatterns[id].name, how, static_cast<unsigned>(rva), it.hooked ? " (entry hooked)" : "", wrong ? "  WRONG PLACE" : "");
		bad += wrong;
	}
	return bad;
}

int main(int argc, char** argv) {
	if (argc < 2) return 2;
	int bad = 0;
	// reference run: remember each address as an RVA
	size_t size = 0;
	uint8_t* m = Load(argv[1], &size, 0);
	auto ref = game_code::Resolve(reinterpret_cast<uintptr_t>(m));
	for (auto& it : ref.item) it.address -= reinterpret_cast<uintptr_t>(m);
	bad += Run(argv[1], 0, nullptr);
	bad += Run(argv[1], 0x40, &ref);
	for (int i = 2; i < argc; ++i) bad += Run(argv[i], 0, &ref);
	printf(bad ? "FAILED %d\n" : "ALL PASSED\n", bad);
	return bad;
}
