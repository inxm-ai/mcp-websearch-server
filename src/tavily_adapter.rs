//! [`SearchEngine`] over Tavily's search API, the fallback when SearXNG
//! fails or finds nothing.

use std::time::Duration;

use async_trait::async_trait;
use serde::{Deserialize, Serialize};

use crate::config::TavilyApiKey;
use crate::contract::TimeRange;
use crate::search::{
    Category, EngineQuery, EngineResponse, EngineResult, SearchEngine, SearchError, MAX_RESULTS,
};

const SEARCH_URL: &str = "https://api.tavily.com/search";
const REQUEST_TIMEOUT: Duration = Duration::from_secs(15);
/// The engine name Tavily's results carry in traces (`search.engines.answered`).
pub const ENGINE_NAME: &str = "tavily";
/// Tavily's cheapest depth: one credit per query.
const SEARCH_DEPTH: &str = "basic";

/// Tavily's `/search` request body. It takes no language: a query in
/// another language is sent as it is.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct TavilyRequest<'a> {
    pub query: &'a str,
    pub topic: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub time_range: Option<&'static str>,
    pub search_depth: &'static str,
    pub max_results: usize,
}

#[derive(Debug, Clone, Default, Deserialize)]
pub struct TavilyResponse {
    #[serde(default)]
    pub results: Vec<TavilyResult>,
}

#[derive(Debug, Clone, Default, Deserialize)]
pub struct TavilyResult {
    pub url: String,
    #[serde(default)]
    pub title: String,
    #[serde(default)]
    pub content: String,
    /// Set for `topic=news` only.
    #[serde(default)]
    pub published_date: Option<String>,
}

fn topic(category: Category) -> &'static str {
    match category {
        Category::General => "general",
        Category::News => "news",
    }
}

fn time_range(range: TimeRange) -> &'static str {
    match range {
        TimeRange::Day => "day",
        TimeRange::Week => "week",
        TimeRange::Month => "month",
        TimeRange::Year => "year",
    }
}

/// The Tavily request for one engine query.
pub fn request_body<'a>(query: &'a str, engine_query: &EngineQuery) -> TavilyRequest<'a> {
    TavilyRequest {
        query,
        topic: topic(engine_query.category),
        time_range: engine_query.time_range.map(time_range),
        search_depth: SEARCH_DEPTH,
        max_results: MAX_RESULTS,
    }
}

/// Tavily's answer in the shape SearXNG's is merged in.
pub fn engine_response(response: TavilyResponse) -> EngineResponse {
    EngineResponse {
        results: response
            .results
            .into_iter()
            .map(|result| EngineResult {
                url: result.url,
                title: result.title,
                content: result.content,
                published_date: result.published_date,
                engines: vec![ENGINE_NAME.to_string()],
            })
            .collect(),
        unresponsive_engines: Vec::new(),
    }
}

pub struct TavilyClient {
    http: reqwest::Client,
    api_key: TavilyApiKey,
}

impl TavilyClient {
    pub fn new(api_key: TavilyApiKey) -> anyhow::Result<Self> {
        Ok(Self {
            http: reqwest::Client::builder()
                .timeout(REQUEST_TIMEOUT)
                .build()?,
            api_key,
        })
    }
}

#[async_trait]
impl SearchEngine for TavilyClient {
    async fn query(
        &self,
        query: &str,
        engine_query: EngineQuery,
    ) -> Result<EngineResponse, SearchError> {
        let response = self
            .http
            .post(SEARCH_URL)
            .bearer_auth(self.api_key.expose())
            .json(&request_body(query, &engine_query))
            .send()
            .await
            .map_err(|error| SearchError::Unreachable(error.without_url().to_string()))?;
        let status = response.status();
        if !status.is_success() {
            return Err(SearchError::Status(status.as_u16()));
        }
        response
            .json::<TavilyResponse>()
            .await
            .map(engine_response)
            .map_err(|error| SearchError::Decode(error.to_string()))
    }
}
