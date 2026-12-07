//! Tavily's request and answer mapping; nothing here calls Tavily.

use mcp_websearch_server::config::TavilyApiKey;
use mcp_websearch_server::contract::TimeRange;
use mcp_websearch_server::search::{Category, EngineQuery, MAX_RESULTS};
use mcp_websearch_server::tavily_adapter::{
    engine_response, request_body, TavilyResponse, TavilyResult, ENGINE_NAME,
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
