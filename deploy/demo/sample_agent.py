"""Deterministic HTTP agent with streamed responses and real OTLP timings."""

import asyncio
import json
import secrets
import time

import httpx
from fastapi import Request
from fastapi.responses import StreamingResponse
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

CASES = [
    ("我要退货，运费谁承担？", "售后"),
    ("帮我查一下物流", "物流"),
    ("请问怎么修改订单？", "订单"),
    ("为什么还没有收到快递？", "物流"),
    ("密码忘记了怎么办？", "账户"),
    ("能帮我申请退款吗？", "售后"),
    ("订单发货后能退货吗？", "售后"),
    ("订单已发出，物流为什么不更新？", "物流"),
    ("账号怎么换绑手机？", "账户"),
    ("快递弄坏了商品，申请赔偿", "售后"),
]


def classify(text, version):
    if version == "context":
        # Deliberately imperfect: a shipping-cost question exposes a regression.
        rules = [("售后", ("赔偿", "退款")), ("物流", ("物流", "快递", "运费")),
                 ("售后", ("退货",)), ("账户", ("账号", "密码")), ("订单", ("订单",))]
    else:
        rules = [("订单", ("订单",)), ("物流", ("物流", "快递")),
                 ("售后", ("退货", "退款")), ("账户", ("账号",))]
    return next((label for label, words in rules if any(word in text for word in words)), "其他")


def install_agent(app):
    @app.post("/demo/agent/{version}")
    async def agent(version: str, request: Request):
        data = await request.json()
        question = str(data.get("question", "")) if isinstance(data, dict) else str(data)
        begin = time.time_ns()
        intent = classify(question, version)
        result = {"intent": intent, "version": version}

        async def stream():
            for part in ("正在识别问题类型…", f"分类结果：{intent}"):
                yield f"event: delta\ndata: {part}\n\n"
                await asyncio.sleep(.12)
            traceparent = request.headers.get("traceparent")
            if traceparent:
                _, trace, parent, _ = traceparent.split("-")
                batch = ExportTraceServiceRequest()
                resource = batch.resource_spans.add()
                resource.resource.attributes.add(key="service.name").value.string_value = "demo-agent"
                spans = resource.scope_spans.add().spans
                root = spans.add(name="客服意图分类", trace_id=bytes.fromhex(trace),
                                 parent_span_id=bytes.fromhex(parent), span_id=secrets.token_bytes(8),
                                 start_time_unix_nano=begin, end_time_unix_nano=time.time_ns(), kind=2)
                root.attributes.add(key="demo.intent").value.string_value = intent
                root.attributes.add(key="demo.version").value.string_value = version
                root.status.code = 1
                async with httpx.AsyncClient(trust_env=False) as client:
                    response = await client.post("http://127.0.0.1:8000/v1/traces",
                        headers={"Authorization": f"Bearer {app.state.token}", "Content-Type": "application/x-protobuf"},
                        content=batch.SerializeToString())
                    response.raise_for_status()
            yield f"event: result\ndata: {json.dumps(result)}\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream")
