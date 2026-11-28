"""Finnhub company news retrieval and local FinBERT sentiment scoring."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import hashlib
from functools import lru_cache

from market_data import finnhub_get


def _fetch_symbol_news(symbol, per_symbol, lookback_days):
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=int(lookback_days))
    items = finnhub_get("company-news", symbol=symbol,
                        **{"from": cutoff.date().isoformat(), "to": now.date().isoformat()})
    articles = {}
    for item in items:
        try:
            published = datetime.fromtimestamp(item["datetime"], timezone.utc)
        except (ValueError, KeyError, TypeError, OverflowError, OSError):
            continue
        title = str(item.get("headline") or "").strip()
        if not title or not cutoff <= published <= now:
            continue
        url = str(item.get("url") or "")
        key = item.get("id") or url or f"{title}|{published.isoformat()}"
        article_id = hashlib.sha256(f"{symbol}|{key}".encode()).hexdigest()[:20]
        articles[article_id] = {
            "article_id": article_id, "symbol": symbol, "title": title[:500],
            "summary": str(item.get("summary") or "")[:1200],
            "publisher": item.get("source") or "Unknown publisher", "url": url,
            "published_at": published.isoformat(), "_published_sort": published.timestamp(),
        }
    return sorted(articles.values(), key=lambda a: a["_published_sort"], reverse=True)[:per_symbol]


def fetch_stock_articles(symbols, per_symbol=3, lookback_days=1, max_workers=6):
    """Fetch recent Finnhub company news for each requested ticker."""
    symbols = list(dict.fromkeys(str(symbol).strip().upper() for symbol in symbols if str(symbol).strip()))
    if not symbols:
        return [], []
    articles, errors = [], []
    with ThreadPoolExecutor(max_workers=max(1, min(int(max_workers), 8))) as executor:
        futures = {
            executor.submit(_fetch_symbol_news, symbol, per_symbol, lookback_days): symbol
            for symbol in symbols
        }
        for future in as_completed(futures):
            symbol = futures[future]
            try:
                articles.extend(future.result())
            except Exception as exc:
                errors.append(f"{symbol}: {str(exc)[:240]}")
    articles.sort(key=lambda article: article["_published_sort"], reverse=True)
    return articles, errors


FINBERT_MODEL = "ProsusAI/finbert"
_LABELS = {0: "Positive", 1: "Negative", 2: "Neutral"}


@lru_cache(maxsize=1)
def _load_finbert():
    import torch
    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(FINBERT_MODEL)
    model = AutoModelForSequenceClassification.from_pretrained(FINBERT_MODEL)
    model.eval()
    return torch, tokenizer, model


def score_articles(articles, batch_size=12):
    """Score article headline/summary pairs with the locally cached FinBERT model."""
    if not articles:
        return {}
    torch, tokenizer, model = _load_finbert()
    results = {}
    for start in range(0, len(articles), max(1, int(batch_size))):
        batch = articles[start:start + max(1, int(batch_size))]
        texts = [" ".join(part for part in (a["title"], a.get("summary", "")) if part) for a in batch]
        inputs = tokenizer(texts, padding=True, truncation=True, max_length=512, return_tensors="pt")
        with torch.inference_mode():
            probabilities = torch.softmax(model(**inputs).logits, dim=-1).cpu().tolist()
        for article, probs in zip(batch, probabilities):
            by_label = {_LABELS[i]: float(prob) for i, prob in enumerate(probs)}
            sentiment = max(by_label, key=by_label.get)
            score = round((by_label["Positive"] - by_label["Negative"]) * 100)
            results[article["article_id"]] = {
                "sentiment": sentiment,
                "score": max(-100, min(100, score)),
                "confidence": round(by_label[sentiment] * 100),
                "rationale": (
                    f"FinBERT probabilities — positive {by_label['Positive']:.0%}, "
                    f"neutral {by_label['Neutral']:.0%}, negative {by_label['Negative']:.0%}."
                ),
            }
    return results
