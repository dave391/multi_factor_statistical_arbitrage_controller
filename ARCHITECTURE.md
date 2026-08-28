# Architecture

```mermaid
flowchart LR
    C["Condor operator"] --> R["Gate universe and launch preflight"]
    R --> B["Binance public contract catalog"]
    R --> G["Gate public catalog and private account state"]
    R --> Y["Saved Gate controller configuration"]
    C --> H["Hummingbot bot lifecycle"]
    Y --> H
    H --> D["Binance candles and funding research cache"]
    D --> S["PCA, OU and funding-orthogonalized signal"]
    S --> P["Four beta-balanced portfolio sleeves"]
    P --> K["Risk and execution controls"]
    K --> E["Gate.io perpetual orders only"]
    H --> T["SQLite state and telemetry"]
    T --> C
```

Condor governs readiness and lifecycle. Hummingbot governs deterministic trading.
The venue boundary is explicit: Binance provides public research data, while
Gate.io provides account state, executable markets, orders, fills, and economic
results.
