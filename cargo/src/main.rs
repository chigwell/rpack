use std::env;
use std::process::{self, Command};

fn main() {
    let result = Command::new("python3")
        .args(["-I", "-c", include_str!("rpack.py")])
        .args(env::args_os().skip(1))
        .status();
    match result {
        Ok(status) => process::exit(status.code().unwrap_or(1)),
        Err(error) => {
            eprintln!("rpack requires python3 (3.11 or newer) on PATH: {error}");
            process::exit(1);
        }
    }
}
