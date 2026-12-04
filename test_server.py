import server
import asyncio
import json

# Start the server background
async def start():
    server.start_background(pairing_pin=None)
    print('Server started')
    # Give it a moment
    await asyncio.sleep(2)
    # Generate pairing info
    pin = server.PAIRING_PIN
    print(f'PIN: {pin}')
    # Build pairing info
    info = server.build_pairing(pin)
    print(f'URL: {info["url"]}')
    print(f'Pair URL: {info["pair_url"]}')
    # Don't stop the server forever, just print info
    # server.stop_background()
    return info

info = asyncio.run(start())
print(f'QR will be at: {info["qr_path"]}')
print(f'Press Ctrl+C to stop the server in background')
import time
try:
    while True:
        time.sleep(60)
except KeyboardInterrupt:
    server.stop_background()
    print('Server stopped')
