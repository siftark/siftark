.PHONY: install test test-live lint format architecture hygiene gate gate-offline clipper-check clipper-status clean clean-check native native-check native-offscreen native-bundle native-bundle-with-search package-release package-wave1

install: ## Install dependencies (including dev group) and sync uv.lock
	uv sync

test: ## Run offline tests (default -m "not live")
	uv run pytest

test-live: ## Run real network live tests (opt-in)
	uv run pytest -m live

lint: ## Run ruff static lint
	uv run ruff check src tests scripts packaging/macos

format: ## Format Python code with ruff
	uv run ruff format src tests

architecture: ## Check runtime import cycles, entry boundaries, and adapter isolation
	uv run python -B scripts/architecture.py --check

hygiene: ## Run automated OSS PII, governance, and packaging hygiene guard
	python3 -B scripts/check_oss_hygiene.py

gate: architecture lint hygiene test ## Full Python verification gate

gate-offline: ## Verify in an offline Linux container
	bash scripts/gate-offline.sh

clean: ## Remove rebuildable caches while preserving virtualenvs and vault data
	python3 -B scripts/clean_generated.py

clean-check: ## Preview rebuildable caches
	python3 -B scripts/clean_generated.py --dry-run

clipper-status: ## Read local inbox totals without launching a browser or app
	@.venv/bin/python -IB scripts/clipper/inbox_status.py

clipper-check: ## Offline syntax and unit check for browser-extension (Node.js 22.7+)
	@for f in browser-extension/*.js; do node --input-type=module --check < "$$f" || exit 1; done
	node --test tests/clipper/*.test.mjs

native: ## Build Rust GPUI native desktop client
	cd desktop-native && cargo build --locked --release

native-check: ## Rust format, clippy, and unit/ui-test checks
	cd desktop-native && cargo fmt --check
	cd desktop-native && cargo clippy --locked --all-targets -- -D warnings
	cd desktop-native && cargo clippy --locked --all-targets --no-default-features --features ui-test -- -D warnings
	cd desktop-native && cargo test --locked
	cd desktop-native && cargo test --locked --no-default-features --features ui-test

native-offscreen: ## Run offscreen GPUI regression suite against a temporary demo vault
	cd desktop-native && cargo build --locked --no-default-features --features ui-test
	swiftc -module-cache-path desktop-native/target/swift-cache scripts/verify_offscreen.swift -o desktop-native/target/verify-offscreen
	.venv/bin/python -IB scripts/native_offscreen.py

native-bundle: ## Build lean macOS Siftark.app bundle without offline embeddings (~300 MB)
	uv run --frozen python -B packaging/macos/build_native.py --without-embeddings

native-bundle-with-search: ## Download pinned Qwen3 weights and bundle offline embeddings
	uv run --frozen python -B packaging/macos/build_native.py --with-embeddings

package-release: ## Build release Siftark.app, versioned arm64 DMG, browser extension ZIP, and SHA256SUMS.txt
	uv run --frozen python -B packaging/macos/build_native.py --without-embeddings --dmg --extension-zip

package-wave1: package-release ## Compatibility alias for package-release
