# Kling cloud scheduling

Install the matching Comfyui-Kling-Wrapper with `py/api/cloud_video.py` on every worker. Enable `kling_async_schedule` in the deployment config. The poll interval defaults to five seconds. All workers that can claim a resumed prompt must support the same providers.

For a rolling install, create `.pause-kling-handoff` in the Account Manager root before starting any new workers. While present, new calls use the original blocking path. Existing ledger calls still replay. After every worker reports `Kling submit/collect enabled` and loads the Kling plugin, remove the marker. Before rollback, pause new handoffs and let all pending calls and resumed workflows finish.

Official Kling video nodes support two-output generation, Turbo, 4.0 and 4.5 text/image generation. Batch draft conversions, Tencent VOD and Vapeur keep their original execution paths. Unknown submissions require reconciliation using the original task record. Do not submit again to probe status.

Run `python -m unittest tests.test_kling_end_to_end` with both plugin checkouts and the ComfyUI environment. The test replaces the API transport and uses temporary databases.
