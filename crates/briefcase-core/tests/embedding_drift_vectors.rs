//! The Rust kernel against `tests/vectors/embedding_drift.json`, which the
//! TypeScript port and the Python bindings also assert.
#![cfg(feature = "embedding-drift")]

use briefcase_core::embedding_drift::{build_profile, check, validity, EmbeddingThresholds};
use serde_json::Value;

const RTOL: f64 = 1e-9;
const ATOL: f64 = 1e-12;

fn differences(expected: &Value, actual: &Value, path: &str, out: &mut Vec<String>) {
    match (expected, actual) {
        (Value::Object(e), Value::Object(a)) => {
            if e.len() != a.len() {
                out.push(format!("{path}: keys differ"));
            }
            for (k, v) in e {
                match a.get(k) {
                    Some(w) => differences(v, w, &format!("{path}.{k}"), out),
                    None => out.push(format!("{path}.{k}: missing")),
                }
            }
        }
        (Value::Array(e), Value::Array(a)) => {
            if e.len() != a.len() {
                out.push(format!("{path}: lengths differ"));
                return;
            }
            for (i, (v, w)) in e.iter().zip(a).enumerate() {
                differences(v, w, &format!("{path}[{i}]"), out);
            }
        }
        (Value::Number(e), Value::Number(a)) if e.is_f64() || a.is_f64() => {
            let (x, y) = (e.as_f64().unwrap(), a.as_f64().unwrap());
            if (x - y).abs() > (RTOL * x.abs().max(y.abs())).max(ATOL) {
                out.push(format!("{path}: expected {x}, got {y}"));
            }
        }
        _ => {
            if expected != actual {
                out.push(format!("{path}: expected {expected}, got {actual}"));
            }
        }
    }
}

fn vectors(v: &Value) -> Vec<Vec<f64>> {
    serde_json::from_value(v.clone()).unwrap()
}

#[test]
fn kernel_matches_the_shared_vectors() {
    let data: Value =
        serde_json::from_str(include_str!("../../../tests/vectors/embedding_drift.json")).unwrap();
    let thresholds: EmbeddingThresholds =
        serde_json::from_value(data["thresholds"].clone()).unwrap();
    let cases = data["checks"].as_array().unwrap();
    assert!(cases.len() >= 6);
    let mut problems = Vec::new();
    for case in cases {
        let name = case["name"].as_str().unwrap();
        let components = case["components"].as_u64().unwrap() as usize;
        let profile = build_profile(&vectors(&case["baseline"]), components).unwrap();
        differences(
            &case["profile"],
            &serde_json::to_value(&profile).unwrap(),
            &format!("{name}.profile"),
            &mut problems,
        );
        let window = if case.get("window_cycle").is_some() {
            let cycle = vectors(&case["window_cycle"]);
            let n = case["window_n"].as_u64().unwrap() as usize;
            (0..n).map(|i| cycle[i % cycle.len()].clone()).collect()
        } else {
            vectors(&case["window"])
        };
        let result = check(&profile, &window, &thresholds).unwrap();
        differences(
            &case["check"],
            &serde_json::to_value(&result).unwrap(),
            &format!("{name}.check"),
            &mut problems,
        );
    }
    let v = &data["validity"];
    let windows = validity(
        &vectors(&v["vectors"]),
        v["baseline_n"].as_u64().unwrap() as usize,
        v["window_n"].as_u64().unwrap() as usize,
        v["components"].as_u64().unwrap() as usize,
        &thresholds,
    )
    .unwrap();
    differences(
        &v["windows"],
        &serde_json::to_value(&windows).unwrap(),
        "validity",
        &mut problems,
    );
    assert!(problems.is_empty(), "{}", problems.join("\n"));
}
