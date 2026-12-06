
.PHONY: build

build:
	@set -e; \
	find dist build -type f \( -name '*.whl' -o -name '*.tar.gz' \) -delete 2>/dev/null || true; \
	rm cyberdrop_dl/aiosqlite; \
	trap 'rm -rf cyberdrop_dl/aiosqlite; ln -s ../vendor/aiosqlite/aiosqlite cyberdrop_dl/aiosqlite' EXIT; \
	cp -a vendor/aiosqlite/aiosqlite cyberdrop_dl/aiosqlite; \
	uv build
