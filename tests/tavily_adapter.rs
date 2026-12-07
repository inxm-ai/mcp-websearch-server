//! Tavily's request and answer mapping; nothing here calls Tavily.

use std::time::Instant;

use async_trait::async_trait;
use mcp_websearch_server::config::TavilyApiKey;
use mcp_websearch_server::contract::{SearchRequest, TimeRange, Topic, DEFAULT_NEWS_DAYS};
use mcp_websearch_server::search::{
    run_search, Category, EngineQuery, EngineResponse, SearchCache, SearchEngine, SearchError,
    CACHE_CAPACITY, CACHE_TTL, MAX_RESULTS,
};
use mcp_websearch_server::tavily_adapter::{
    engine_response, published_day, request_body, TavilyResponse, TavilyResult, ENGINE_NAME,
};

#[test]
fn a_news_query_asks_tavily_for_news_in_the_same_range() {
    let engine_query = EngineQuery {
        category: Category::News,
        time_range: Some(TimeRange::Week),
        language: Some("de".to_string()),
    };
    let body = serde_json::to_value(request_body("KUKA Aufträge", &engine_query))
        .unwrap_or_else(|error| panic!("{error}"));
    assert_eq!(
        body,
        serde_json::json!({
            "query": "KUKA Aufträge",
            "topic": "news",
            "time_range": "week",
            "search_depth": "basic",
            "max_results": MAX_RESULTS,
        })
    );
}

#[test]
fn a_general_query_without_a_range_sends_none() {
    let engine_query = EngineQuery {
        category: Category::General,
        time_range: None,
        language: None,
    };
    let body = serde_json::to_value(request_body("q", &engine_query))
        .unwrap_or_else(|error| panic!("{error}"));
    assert_eq!(body["topic"], "general");
    assert!(body.get("time_range").is_none());
}

#[test]
fn tavily_results_keep_their_date_and_name_tavily_as_the_engine() {
    let response = engine_response(TavilyResponse {
        results: vec![TavilyResult {
            url: "https://news.example/kuka".to_string(),
            title: "KUKA".to_string(),
            content: "text".to_string(),
            published_date: Some("2026-12-05".to_string()),
        }],
    });
    assert_eq!(response.results.len(), 1);
    assert_eq!(response.results[0].engines, vec![ENGINE_NAME.to_string()]);
    assert_eq!(
        response.results[0].published_date.as_deref(),
        Some("2026-12-05")
    );
    assert!(response.unresponsive_engines.is_empty());
}

#[test]
fn the_api_key_never_shows_in_debug_output() {
    let key = TavilyApiKey::new("tvly-not-a-real-key".to_string());
    assert!(!format!("{key:?}").contains("tvly"));
}

#[test]
fn tavily_dates_become_the_day_snippets_show() {
    assert_eq!(
        published_day("Tue, 11 Mar 2025 17:00:00 GMT").as_deref(),
        Some("2025-03-11")
    );
    assert_eq!(
        published_day("2025-03-11T17:00:00Z").as_deref(),
        Some("2025-03-11")
    );
    assert_eq!(published_day("last Tuesday"), None);
}

/// SearXNG, down.
struct DownEngine;

#[async_trait]
impl SearchEngine for DownEngine {
    async fn query(&self, _: &str, _: EngineQuery) -> Result<EngineResponse, SearchError> {
        Err(SearchError::Status(503))
    }
}

/// Tavily, answering news with its own date format.
struct DatedTavily;

#[async_trait]
impl SearchEngine for DatedTavily {
    async fn query(&self, _: &str, query: EngineQuery) -> Result<EngineResponse, SearchError> {
        let dated = query.category == Category::News;
        Ok(engine_response(TavilyResponse {
            results: vec![TavilyResult {
                url: format!("https://news.example/{}", query.category.as_searxng()),
                title: "KUKA".to_string(),
                content: "KUKA wins an order".to_string(),
                published_date: dated.then(|| "Tue, 11 Mar 2025 17:00:00 GMT".to_string()),
            }],
        }))
    }
}

#[tokio::test]
async fn a_fallen_back_news_hit_shows_its_date() {
    let cache = SearchCache::new(CACHE_TTL, CACHE_CAPACITY);
    let search = SearchRequest {
        query: "KUKA".to_string(),
        topic: Topic::News,
        time_range: None,
        days: DEFAULT_NEWS_DAYS,
        start_date: None,
        end_date: None,
        languages: None,
    };
    let outcome = run_search(
        &DownEngine,
        Some(&DatedTavily),
        &cache,
        &search,
        Instant::now(),
    )
    .await
    .unwrap_or_else(|error| panic!("search failed: {error}"));
    assert!(
        outcome.response.results[0]
            .snippet
            .starts_with("2025-03-11 — "),
        "{:?}",
        outcome.response.results[0]
    );
}
