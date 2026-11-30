PYTHON ?= python3

MENTOR_CARGO ?= cargo
MENTOR_CARGO_FLAGS ?=
MENTOR_SOURCE := external/spire-mentor
MENTOR_TARGET := $(CURDIR)/local/mentor/target
MENTOR_LIB_EXT := $(if $(filter Darwin,$(shell uname -s)),dylib,so)

.PHONY: mentor-deps mentor-build

mentor-deps:
	git submodule update --init --recursive $(MENTOR_SOURCE)

mentor-build:
	cd $(MENTOR_SOURCE)/sts2-rs && CARGO_TARGET_DIR="$(MENTOR_TARGET)" PYO3_PYTHON="$(PYTHON)" "$(MENTOR_CARGO)" build -p sts2-py --lib --features pyo3/extension-module --locked --release $(MENTOR_CARGO_FLAGS)
	cp "$(MENTOR_TARGET)/release/libsts2_rs.$(MENTOR_LIB_EXT)" local/mentor/sts2_rs.abi3.so

.PHONY: alphadefect-deps

alphadefect-deps:
	git submodule update --init external/alphadefect
