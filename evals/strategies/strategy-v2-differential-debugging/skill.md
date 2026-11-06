---
name: strategy-v2-differential-debugging
description: candidate: differential debugging discipline (auto-generated, T5.3 half-auto)
globs: []
alwaysApply: false
parent: null
---

Compare failing and passing cases side by side. For each failure, run minimal variants that differ only in the triggering dimension—leap versus non-leap, shallow versus deep copy, populated versus empty exception state—and diff traces, outputs, and object identity. Edit the divergence point, not the symptom.
