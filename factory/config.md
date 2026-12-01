# Factory config

The dispatcher reads this file at the start of every pass. Changes take effect on the next pass.

- Max workers: 3
- Dispatcher model: `{"instanceId": "claudeAgent", "model": "claude-sonnet-5-5", "options": {"effort": "high"}}`
- Worker model: `{"instanceId": "claudeAgent", "model": "claude-opus-5-5", "options": {"effort": "medium"}}`

A model is a T3 `modelSelection`. `effort` is the reasoning effort. T3's `orchestrator_capabilities` lists the models and options that are available.
