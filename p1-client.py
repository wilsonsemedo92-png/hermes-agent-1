
import asyncio, json, sys
from websockets.asyncio.client import connect
from hermes_cli.gateway_client import GatewayClient

async def main():
    url, home, profile, instance, cwd, prompt = sys.argv[1:7]
    from tests.gateway.test_normal_runtime_boot import control
    from pathlib import Path
    grant = control(Path(home), "session-ticket", {"profile_id": profile, "instance_id": instance,
                                                  "purpose": "interactive"})
    async with connect(url, subprotocols=["hermes-gateway-v1", "hermes-gateway-ticket." + grant["ticket"]]) as ws:
        async with GatewayClient(ws) as client:
            created = await client.rpc("session.create", request_id="p1-oneshot", source="oneshot", cwd=cwd)
            admitted = await client.rpc("prompt.submit", session_id=created["session_id"],
                                        input_id="p1-input", text=prompt)
            print(json.dumps({"session_id": created["session_id"],
                              "admission_id": admitted["admission_id"]}), flush=True)
            while True:
                await asyncio.sleep(60)

asyncio.run(main())
