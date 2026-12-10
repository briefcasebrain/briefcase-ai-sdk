//! Python bindings for cost calculation

use briefcase_core::{
    BudgetAlert, BudgetStatus, CostCalculator, CostEstimate, ModelPricing, RateCard, TokenUsage,
};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};

/// Parse an optional rate-card string into a [`RateCard`], surfacing parse
/// errors as Python `ValueError`. `None` yields the default (first-party
/// standard) card.
fn parse_rate_card(rate_card: Option<&str>) -> PyResult<RateCard> {
    match rate_card {
        None => Ok(RateCard::default()),
        Some(s) => RateCard::parse(s)
            .map_err(|e| PyErr::new::<pyo3::exceptions::PyValueError, _>(e.to_string())),
    }
}

/// Python wrapper for CostCalculator
#[pyclass(name = "CostCalculator")]
pub struct PyCostCalculator {
    pub inner: CostCalculator,
}

#[pymethods]
impl PyCostCalculator {
    /// Create new cost calculator
    #[new]
    fn new() -> Self {
        Self {
            inner: CostCalculator::new(),
        }
    }

    /// Estimate cost for a model.
    ///
    /// The optional keyword-only `rate_card` selects a platform/tier/modifier
    /// pricing scheme (e.g. `"batch"`, `"bedrock:batch"`, `"first_party:fast"`);
    /// omitting it (or passing `"standard"`) uses first-party standard pricing.
    /// The `cache_*_tokens` arguments bill prompt-cache reads/writes separately.
    #[pyo3(signature = (
        model_name,
        input_tokens,
        output_tokens,
        *,
        rate_card=None,
        cache_read_tokens=None,
        cache_write_5m_tokens=None,
        cache_write_1h_tokens=None,
    ))]
    #[allow(clippy::too_many_arguments)]
    fn estimate_cost(
        &self,
        model_name: String,
        input_tokens: u32,
        output_tokens: u32,
        rate_card: Option<String>,
        cache_read_tokens: Option<u32>,
        cache_write_5m_tokens: Option<u32>,
        cache_write_1h_tokens: Option<u32>,
    ) -> PyResult<PyCostEstimate> {
        let card = parse_rate_card(rate_card.as_deref())?;
        let usage = TokenUsage {
            input_tokens: input_tokens as usize,
            output_tokens: output_tokens as usize,
            cache_read_tokens: cache_read_tokens.unwrap_or(0) as usize,
            cache_write_5m_tokens: cache_write_5m_tokens.unwrap_or(0) as usize,
            cache_write_1h_tokens: cache_write_1h_tokens.unwrap_or(0) as usize,
        };
        match self.inner.estimate_cost_with_card(&model_name, usage, card) {
            Ok(estimate) => Ok(PyCostEstimate { inner: estimate }),
            Err(e) => Err(PyErr::new::<pyo3::exceptions::PyValueError, _>(
                e.to_string(),
            )),
        }
    }

    /// Estimate cost from text, optionally under a `rate_card`.
    #[pyo3(signature = (model_name, input_text, estimated_output_tokens, *, rate_card=None))]
    fn estimate_cost_from_text(
        &self,
        model_name: String,
        input_text: String,
        estimated_output_tokens: u32,
        rate_card: Option<String>,
    ) -> PyResult<PyCostEstimate> {
        let card = parse_rate_card(rate_card.as_deref())?;
        match self.inner.estimate_cost_from_text_with_card(
            &model_name,
            &input_text,
            estimated_output_tokens as usize,
            card,
        ) {
            Ok(estimate) => Ok(PyCostEstimate { inner: estimate }),
            Err(e) => Err(PyErr::new::<pyo3::exceptions::PyValueError, _>(
                e.to_string(),
            )),
        }
    }

    /// Project monthly cost, optionally under a `rate_card`.
    ///
    /// The daily token counts are totals across many requests, so they are
    /// not limited to the model's per-request context window.
    #[pyo3(signature = (model_name, daily_input_tokens, daily_output_tokens, days_per_month, *, rate_card=None))]
    fn project_monthly_cost(
        &self,
        model_name: String,
        daily_input_tokens: u64,
        daily_output_tokens: u64,
        days_per_month: f64,
        rate_card: Option<String>,
    ) -> PyResult<f64> {
        let card = parse_rate_card(rate_card.as_deref())?;
        match self.inner.project_monthly_cost_with_card(
            &model_name,
            daily_input_tokens as usize,
            daily_output_tokens as usize,
            days_per_month,
            card,
        ) {
            Ok(projection) => Ok(projection.monthly_cost),
            Err(e) => Err(PyErr::new::<pyo3::exceptions::PyValueError, _>(
                e.to_string(),
            )),
        }
    }

    /// Compare two models for cost efficiency
    fn compare_models(
        &self,
        model_a: String,
        model_b: String,
        input_tokens: u32,
        output_tokens: u32,
    ) -> PyResult<Py<PyAny>> {
        match self.inner.compare_models(
            &model_a,
            &model_b,
            input_tokens as usize,
            output_tokens as usize,
        ) {
            Ok(comparison) => Python::attach(|py| {
                let dict = pyo3::types::PyDict::new(py);
                dict.set_item("cheaper_model", &comparison.cheaper_model)?;
                dict.set_item("savings", comparison.savings)?;
                dict.set_item("percent_difference", comparison.percent_difference)?;
                Ok(dict.into())
            }),
            Err(e) => Err(PyErr::new::<pyo3::exceptions::PyValueError, _>(
                e.to_string(),
            )),
        }
    }

    /// Get cheapest model with minimum context window
    fn get_cheapest_model(&self, min_context_window: u32) -> Option<String> {
        self.inner
            .get_cheapest_model(min_context_window as usize)
            .map(|pricing| pricing.model_name.clone())
    }

    /// Get models under cost threshold per 1k tokens
    fn get_models_under_cost(&self, max_cost_per_1k: f64) -> PyResult<Py<PyAny>> {
        let models = self.inner.get_models_under_cost(max_cost_per_1k);
        Python::attach(|py| {
            let list = PyList::empty(py);
            for model in models {
                list.append(&model.model_name)?;
            }
            Ok(list.into())
        })
    }

    /// Get models by provider
    fn get_models_by_provider(&self, provider: String) -> PyResult<Py<PyAny>> {
        let models = self.inner.get_models_by_provider(&provider);
        Python::attach(|py| {
            let list = PyList::empty(py);
            for model in models {
                list.append(&model.model_name)?;
            }
            Ok(list.into())
        })
    }

    /// Check budget status
    fn check_budget(&self, current_spend: f64, budget_limit: f64) -> PyBudgetStatus {
        let status = self.inner.check_budget(current_spend, budget_limit);
        PyBudgetStatus { inner: status }
    }

    /// Estimate tokens from text (rough approximation: 1 token per 4 characters)
    fn estimate_tokens(&self, text: String) -> u32 {
        (text.len() / 4).max(1) as u32
    }

    /// Get all available models
    fn get_available_models(&self) -> PyResult<Py<PyAny>> {
        let models = self.inner.get_all_models();
        Python::attach(|py| {
            let list = PyList::empty(py);
            for model in models {
                list.append(&model.model_name)?;
            }
            Ok(list.into())
        })
    }

    /// Add a model, or replace the pricing of an existing one. Costs are USD
    /// per 1,000 tokens. Replacing a built-in model prices it at exactly
    /// these flat rates (its cache, long-context and tier data is dropped).
    #[pyo3(signature = (
        model_name,
        provider,
        input_cost_per_1k_tokens,
        output_cost_per_1k_tokens,
        context_window,
        max_output_tokens=None,
    ))]
    fn add_model(
        &mut self,
        model_name: String,
        provider: String,
        input_cost_per_1k_tokens: f64,
        output_cost_per_1k_tokens: f64,
        context_window: usize,
        max_output_tokens: Option<usize>,
    ) {
        self.inner.add_model(ModelPricing {
            model_name,
            provider,
            input_cost_per_1k_tokens,
            output_cost_per_1k_tokens,
            context_window,
            max_output_tokens,
        });
    }

    /// Remove a model. Returns whether it was registered.
    fn remove_model(&mut self, model_name: &str) -> bool {
        self.inner.remove_model(model_name).is_some()
    }

    /// Add or override models from a JSON string and return how many were
    /// loaded. Schema: `{"models": [{"model_name", "provider",
    /// "input_cost_per_1k_tokens", "output_cost_per_1k_tokens",
    /// "context_window", "max_output_tokens" (optional)}]}`, costs in USD
    /// per 1,000 tokens. Raises `ValueError` and loads nothing if invalid.
    fn load_pricing_json(&mut self, json: &str) -> PyResult<usize> {
        self.inner
            .load_pricing_json(json)
            .map_err(|e| PyErr::new::<pyo3::exceptions::PyValueError, _>(e.to_string()))
    }

    /// `load_pricing_json` from a file path.
    fn load_pricing_file(&mut self, path: std::path::PathBuf) -> PyResult<usize> {
        self.inner
            .load_pricing_file(path)
            .map_err(|e| PyErr::new::<pyo3::exceptions::PyValueError, _>(e.to_string()))
    }

    /// Get representative rate-card identifiers accepted by `rate_card=`.
    /// Any `platform:tier` combination plus modifiers is also valid.
    fn get_available_rate_cards(&self) -> Vec<String> {
        self.inner.available_rate_cards()
    }

    /// String representation
    fn __repr__(&self) -> String {
        "CostCalculator()".to_string()
    }
}

/// Python wrapper for CostEstimate
#[pyclass(name = "CostEstimate")]
pub struct PyCostEstimate {
    pub inner: CostEstimate,
}

#[pymethods]
impl PyCostEstimate {
    /// Get model name
    #[getter]
    fn model_name(&self) -> String {
        self.inner.model_name.clone()
    }

    /// Get currency
    #[getter]
    fn currency(&self) -> String {
        self.inner.currency.clone()
    }

    /// Get input tokens
    #[getter]
    fn input_tokens(&self) -> usize {
        self.inner.input_tokens
    }

    /// Get output tokens
    #[getter]
    fn output_tokens(&self) -> usize {
        self.inner.output_tokens
    }

    /// Get input cost
    #[getter]
    fn input_cost(&self) -> f64 {
        self.inner.input_cost
    }

    /// Get output cost
    #[getter]
    fn output_cost(&self) -> f64 {
        self.inner.output_cost
    }

    /// Get prompt-cache cost (0.0 unless cache tokens were supplied)
    #[getter]
    fn cache_cost(&self) -> f64 {
        self.inner.cache_cost
    }

    /// Get total cost
    #[getter]
    fn total_cost(&self) -> f64 {
        self.inner.total_cost
    }

    /// Get average cost per token
    #[getter]
    fn cost_per_token(&self) -> f64 {
        if self.inner.input_tokens + self.inner.output_tokens > 0 {
            self.inner.total_cost / (self.inner.input_tokens + self.inner.output_tokens) as f64
        } else {
            0.0
        }
    }

    /// Convert to dictionary
    fn to_dict(&self) -> PyResult<Py<PyAny>> {
        Python::attach(|py| {
            let dict = PyDict::new(py);
            dict.set_item("model_name", &self.inner.model_name)?;
            dict.set_item("currency", &self.inner.currency)?;
            dict.set_item("input_tokens", self.inner.input_tokens)?;
            dict.set_item("output_tokens", self.inner.output_tokens)?;
            dict.set_item("input_cost", self.inner.input_cost)?;
            dict.set_item("output_cost", self.inner.output_cost)?;
            dict.set_item("cache_cost", self.inner.cache_cost)?;
            dict.set_item("total_cost", self.inner.total_cost)?;
            dict.set_item("cost_per_token", self.cost_per_token())?;
            Ok(dict.into())
        })
    }

    /// String representation
    fn __repr__(&self) -> String {
        format!(
            "CostEstimate(model='{}', total_cost=${:.4})",
            self.inner.model_name, self.inner.total_cost
        )
    }
}

/// Python wrapper for BudgetStatus
#[pyclass(name = "BudgetStatus")]
pub struct PyBudgetStatus {
    pub inner: BudgetStatus,
}

#[pymethods]
impl PyBudgetStatus {
    /// Get budget alert level
    #[getter]
    fn status(&self) -> String {
        match self.inner.status {
            BudgetAlert::Ok => "ok".to_string(),
            BudgetAlert::Warning => "warning".to_string(),
            BudgetAlert::Critical => "critical".to_string(),
            BudgetAlert::Exceeded => "exceeded".to_string(),
        }
    }

    /// Get current spend
    #[getter]
    fn current_spend(&self) -> f64 {
        self.inner.spent_usd
    }

    /// Get budget limit
    #[getter]
    fn budget_limit(&self) -> f64 {
        self.inner.budget_usd
    }

    /// Get remaining budget
    #[getter]
    fn remaining_budget(&self) -> f64 {
        self.inner.remaining_usd
    }

    /// Get percentage used
    #[getter]
    fn percent_used(&self) -> f64 {
        self.inner.percent_used
    }

    /// Get budget alert status as string
    #[getter]
    fn alert_message(&self) -> String {
        format!(
            "Budget is {}% used - {}",
            self.inner.percent_used as i32, // truncated, so 79.9% reads 79% like its "ok" status
            self.status()
        )
    }

    /// Convert to dictionary
    fn to_dict(&self) -> PyResult<Py<PyAny>> {
        Python::attach(|py| {
            let dict = PyDict::new(py);
            dict.set_item("status", self.status())?;
            dict.set_item("current_spend", self.inner.spent_usd)?;
            dict.set_item("budget_limit", self.inner.budget_usd)?;
            dict.set_item("remaining_budget", self.inner.remaining_usd)?;
            dict.set_item("percent_used", self.inner.percent_used)?;
            dict.set_item("alert_message", self.alert_message())?;
            Ok(dict.into())
        })
    }

    /// String representation
    fn __repr__(&self) -> String {
        format!(
            "BudgetStatus(status='{}', percent_used={:.1}%)",
            self.status(),
            self.inner.percent_used
        )
    }
}

/// Canonicalizes a platform-qualified model id (region and vendor prefixes,
/// date stamps, version suffixes) to a pricing-table key. Cost estimation
/// applies this automatically when the exact id is not registered.
#[pyfunction]
pub fn normalize_model_id(model_id: &str) -> String {
    CostCalculator::normalize_model_id(model_id)
}
