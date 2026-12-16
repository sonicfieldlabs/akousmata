# Default encoder capabilities

GET /api/capabilities reports the default deployment and default_encoder_options for the
supported encoder families. These records describe the default binding only. The separate
acoustic status endpoint lists configured alternative models. Keep the space identity,
revision, dimensions, preprocessing, pooling and metric together when comparing embeddings.

The catalog reads runtime admission without opening the acoustic index or recovering jobs.
A configured mock reports simulated and cannot qualify a real encoder. A managed reservation
is a point-in-time estimate. The encoder verifies its artifacts and acquires a lease for work.

The additive `encoder_deployments` list identifies each configured alternative
by its manifest ID. For read-only selection use the acoustic status endpoint
with `catalog_only=true` and optional `model_id`. Plain status also inspects the
index and may recover jobs. Never infer eligibility from configured names alone.
