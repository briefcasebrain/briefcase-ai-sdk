//! Python bindings for baseline-versus-window embedding drift. Profiles,
//! thresholds and results cross the boundary as JSON text.

use briefcase_core::embedding_drift::{self, EmbeddingProfile, EmbeddingThresholds};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

fn value_error(e: impl ToString) -> PyErr {
    PyValueError::new_err(e.to_string())
}

fn thresholds(json_text: Option<&str>) -> PyResult<EmbeddingThresholds> {
    match json_text {
        Some(text) => serde_json::from_str(text).map_err(value_error),
        None => Ok(EmbeddingThresholds::default()),
    }
}

/// Profile JSON for baseline `vectors`, keeping `components` principal directions.
#[pyfunction]
#[pyo3(signature = (vectors, components=embedding_drift::DEFAULT_COMPONENTS))]
pub fn embedding_profile(
    py: Python<'_>,
    vectors: Vec<Vec<f64>>,
    components: usize,
) -> PyResult<String> {
    let profile = py
        .detach(move || embedding_drift::build_profile(&vectors, components))
        .map_err(value_error)?;
    serde_json::to_string(&profile).map_err(value_error)
}

/// Check JSON for window `vectors` against a profile JSON.
#[pyfunction]
#[pyo3(signature = (profile_json, vectors, thresholds_json=None))]
pub fn embedding_check(
    py: Python<'_>,
    profile_json: &str,
    vectors: Vec<Vec<f64>>,
    thresholds_json: Option<&str>,
) -> PyResult<String> {
    let profile: EmbeddingProfile = serde_json::from_str(profile_json).map_err(value_error)?;
    let t = thresholds(thresholds_json)?;
    let result = py
        .detach(move || embedding_drift::check(&profile, &vectors, &t))
        .map_err(value_error)?;
    serde_json::to_string(&result).map_err(value_error)
}
