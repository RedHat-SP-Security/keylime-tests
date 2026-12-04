// Decode an EAR JWT with the ear 0.6.0 crate (the EAR implementation used by
// trustee), so the Python token factory is checked against an independent
// implementation and not only against its own validator.
//
// usage: ear-crosscheck <token-file> <public-jwk-file> <alg>
//   exit 0: decoded, signature verified and Ear::validate() passed
//   exit 1: rejected (signature, claims or validation)
//   exit 2: usage error

use ear::{Algorithm, Ear};
use std::process::exit;

fn main() {
    let args: Vec<String> = std::env::args().collect();
    if args.len() != 4 {
        eprintln!("usage: {} <token-file> <public-jwk-file> <alg>", args[0]);
        exit(2);
    }
    let token = std::fs::read_to_string(&args[1]).unwrap_or_else(|e| {
        eprintln!("cannot read {}: {e}", args[1]);
        exit(2)
    });
    let jwk = std::fs::read(&args[2]).unwrap_or_else(|e| {
        eprintln!("cannot read {}: {e}", args[2]);
        exit(2)
    });
    let alg = match args[3].as_str() {
        "ES256" => Algorithm::ES256,
        "ES384" => Algorithm::ES384,
        "EdDSA" => Algorithm::EdDSA,
        "PS256" => Algorithm::PS256,
        other => {
            eprintln!("unsupported alg {other}");
            exit(2)
        }
    };
    match Ear::from_jwt_jwk(token.trim(), alg, &jwk) {
        Ok(ear) => match ear.validate() {
            Ok(()) => {
                let submods: Vec<String> = ear
                    .submods
                    .iter()
                    .map(|(k, a)| format!("{k}={:?}", a.status))
                    .collect();
                println!(
                    "OK profile={} status={:?} nonce={:?} submods=[{}]",
                    ear.profile,
                    ear.status,
                    ear.nonce,
                    submods.join(", ")
                );
            }
            Err(e) => {
                println!("INVALID {e}");
                exit(1);
            }
        },
        Err(e) => {
            println!("REJECTED {e}");
            exit(1);
        }
    }
}
