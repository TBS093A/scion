//! Optional end-to-end coverage of the Python bridge with the real CLI and TLS server.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]

mod cli_support;

use cli_support::Harness;
use scion_conformance::TestCluster;
use std::path::Path;
use std::process::Command;

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
#[ignore = "requires SCION_AGENTS_PYTHON with agents/requirements.txt installed"]
async fn native_git_roundtrip() {
    let h = Harness::start(false).await;
    h.land_change(&TestCluster::gh("bob"), &[("shared.txt", b"base\n")], 9091)
        .await;
    let python = std::env::var_os("SCION_AGENTS_PYTHON").expect("set SCION_AGENTS_PYTHON");
    let script = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../agents/test_agents.py");
    let bin = Path::new(env!("CARGO_BIN_EXE_scion")).parent().unwrap();
    let path = std::env::var_os("PATH").unwrap();
    let paths = std::iter::once(bin.to_path_buf()).chain(std::env::split_paths(&path));
    let mut cmd = Command::new(python);
    cmd.arg(script)
        .arg("Workspaces.test_native")
        .env_clear()
        .env("PATH", std::env::join_paths(paths).unwrap())
        .env("HOME", h.home.path())
        .env("SCION_AGENTS_FIXTURE", "1")
        .env("SCION_ENDPOINT", &h.endpoint)
        .env("SCION_CA_FILE", &h.ca_file)
        .env(
            "SCION_TOKEN",
            h.cluster.token_for(&TestCluster::gh("alice")),
        );
    let status = tokio::task::spawn_blocking(move || cmd.status())
        .await
        .unwrap()
        .unwrap();
    assert!(status.success());
}
