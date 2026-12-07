//! When `search` spans close. Its own test binary: tracing caches whether a
//! callsite is enabled process-wide, so a test elsewhere in the same binary
//! that hits these callsites without a subscriber can disable them here.

use std::sync::{Arc, Mutex};
use std::time::Instant;

use async_trait::async_trait;
use mcp_websearch_server::contract::{SearchRequest, Topic, DEFAULT_NEWS_DAYS};
use mcp_websearch_server::search::{
    run_search, EngineQuery, EngineResponse, EngineResult, SearchCache, SearchEngine, SearchError,
    CACHE_CAPACITY, CACHE_TTL,
};

fn hit(url: &str) -> EngineResult {
    EngineResult {
        url: url.to_string(),
        title: url.to_string(),
        content: url.to_string(),
        published_date: None,
        engines: Vec::new(),
    }
}

/// Tavily, answering every query with one hit.
struct OneHitFallback;

#[async_trait]
impl SearchEngine for OneHitFallback {
    async fn query(&self, _: &str, _: EngineQuery) -> Result<EngineResponse, SearchError> {
        Ok(EngineResponse {
            results: vec![hit("https://tavily.example/1")],
            unresponsive_engines: Vec::new(),
        })
    }
}

/// Answers German with hits and French with nothing, so only French falls
/// back.
struct GermanOnlyEngine;

#[async_trait]
impl SearchEngine for GermanOnlyEngine {
    async fn query(
        &self,
        _query: &str,
        engine_query: EngineQuery,
    ) -> Result<EngineResponse, SearchError> {
        let results = match engine_query.language.as_deref() {
            Some("de") => vec![hit("https://de.example/1")],
            _ => Vec::new(),
        };
        Ok(EngineResponse {
            results,
            unresponsive_engines: Vec::new(),
        })
    }
}

/// Records each span's name and language when it closes.
#[derive(Clone, Default)]
struct ClosedSpans(Arc<Mutex<Vec<String>>>);

struct SpanLabel(String);

#[derive(Default)]
struct LanguageField(String);

impl tracing::field::Visit for LanguageField {
    fn record_str(&mut self, field: &tracing::field::Field, value: &str) {
        if field.name() == "search.language" {
            self.0 = value.to_string();
        }
    }

    fn record_debug(&mut self, _: &tracing::field::Field, _: &dyn std::fmt::Debug) {}
}

impl<S> tracing_subscriber::Layer<S> for ClosedSpans
where
    S: tracing::Subscriber + for<'span> tracing_subscriber::registry::LookupSpan<'span>,
{
    fn on_new_span(
        &self,
        attributes: &tracing::span::Attributes<'_>,
        id: &tracing::span::Id,
        context: tracing_subscriber::layer::Context<'_, S>,
    ) {
        let mut language = LanguageField::default();
        attributes.record(&mut language);
        if let Some(span) = context.span(id) {
            let label = format!("{}:{}", attributes.metadata().name(), language.0);
            span.extensions_mut().insert(SpanLabel(label));
        }
    }

    fn on_close(&self, id: tracing::span::Id, context: tracing_subscriber::layer::Context<'_, S>) {
        if let Some(span) = context.span(&id) {
            if let Some(label) = span.extensions().get::<SpanLabel>() {
                self.0
                    .lock()
                    .unwrap_or_else(std::sync::PoisonError::into_inner)
                    .push(label.0.clone());
            }
        }
    }
}

#[test]
fn each_searxng_span_closes_before_the_fallback_it_does_not_wait_for() {
    use tracing_subscriber::layer::SubscriberExt;

    let closed = ClosedSpans::default();
    let subscriber = tracing_subscriber::registry().with(closed.clone());
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap_or_else(|error| panic!("runtime: {error}"));
    let search = SearchRequest {
        query: "q".to_string(),
        topic: Topic::General,
        time_range: None,
        days: DEFAULT_NEWS_DAYS,
        start_date: None,
        end_date: None,
        languages: Some(vec!["de".to_string(), "fr".to_string()]),
    };

    tracing::subscriber::with_default(subscriber, || {
        runtime.block_on(async {
            let cache = SearchCache::new(CACHE_TTL, CACHE_CAPACITY);
            run_search(
                &GermanOnlyEngine,
                Some(&OneHitFallback),
                &cache,
                &search,
                Instant::now(),
            )
            .await
            .unwrap_or_else(|error| panic!("search failed: {error}"));
        });
    });

    let closed = closed
        .0
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner)
        .clone();
    assert_eq!(
        closed,
        vec![
            "search.engine_query:de".to_string(),
            "search.engine_query:fr".to_string(),
            "search.fallback_query:".to_string(),
        ]
    );
}
