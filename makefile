
.PHONY: build

build:
	@set -e; \
	find dist build -type f \( -name '*.whl' -o -name '*.tar.gz' \) -delete 2>/dev/null || true; \
	rm -rf cyberdrop_dl/_aiosqlite; \
	trap 'rm -rf cyberdrop_dl/_aiosqlite' EXIT; \
	cp -a vendor/aiosqlite/aiosqlite cyberdrop_dl/_aiosqlite; \
	uv build
