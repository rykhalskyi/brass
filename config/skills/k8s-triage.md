# Kubernetes Triage

When diagnosing a workload that is crashing or failing to schedule:

1. Check pod status and events: `kubectl describe pod <name>`.
2. Read recent logs, including the previous container: `kubectl logs <name> --previous`.
3. Confirm resource requests/limits and node capacity; look for `OOMKilled`,
   `Evicted`, or `FailedScheduling`.
4. Verify image, pull secrets, and config/secret references.
5. Check readiness/liveness probes for misconfiguration.
6. Summarize the most likely cause and the exact next command to confirm it.

Prefer concrete commands and observed evidence over speculation.
