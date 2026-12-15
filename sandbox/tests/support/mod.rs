use std::path::PathBuf;

pub(crate) fn bin_path() -> PathBuf {
    resolve_bin(option_env!("CARGO_BIN_EXE_cs-sandbox"))
}

// Cargo also supplies the path when running integration tests. A compiler
// wrapper can drop environment keys containing a hyphen before rustc sees them.
pub(crate) fn resolve_bin(compiled: Option<&str>) -> PathBuf {
    compiled
        .map(PathBuf::from)
        .or_else(|| std::env::var_os("CARGO_BIN_EXE_cs-sandbox").map(PathBuf::from))
        .unwrap_or_else(|| panic!("Cargo did not provide CARGO_BIN_EXE_cs-sandbox"))
}
