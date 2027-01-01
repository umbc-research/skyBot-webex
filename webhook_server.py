"""
WebEx Webhook Server for SkyBot

Receives incoming messages from WebEx and routes them to the bot.
"""

from flask import Flask, request, jsonify, redirect
from urllib.parse import urlencode
from uuid import UUID
import hmac
import logging
import threading

app = Flask(__name__)

# Bot instance (set by main.py on startup)
_bot = None
_webhook_secret = None


def set_bot(bot_instance, webhook_secret):
    """Set the bot instance for handling commands."""
    global _bot, _webhook_secret
    _bot = bot_instance
    _webhook_secret = webhook_secret.encode() if webhook_secret else None


def _run_command(**kwargs):
    try:
        _bot.handle_message(**kwargs)
    except Exception:
        logging.getLogger(__name__).exception("Command handler failed")


@app.route('/health', methods=['GET'])
def health_check():
    """Health check endpoint."""
    return jsonify({
        'status': 'healthy',
        'bot_connected': _bot is not None
    })


@app.route('/webhook', methods=['GET'])
def open_webex_link():
    """Open a space or message from an RT HTTPS link using Webex’s native link format."""
    params = {}
    for key in ("space", "message"):
        if key == "message" and key not in request.args:
            continue
        try:
            params[key] = str(UUID(request.args.get(key, "")))
        except ValueError:
            return "Invalid Webex space or message ID.", 400
    return redirect("webexteams://im?" + urlencode(params))


@app.route('/webhook', methods=['POST'])
def webhook_handler():
    """
    Handle incoming WebEx webhook events.

    WebEx sends a POST with event data when messages are created.
    We need to fetch the full message content separately (WebEx doesn't include it).
    """
    if _bot is None or _webhook_secret is None:
        return jsonify({'status': 'error', 'message': 'Webhook not configured'}), 503

    # WebEx signs the raw HTTP body using the secret supplied at registration.
    signature = request.headers.get('X-Spark-Signature', '').encode()
    expected = hmac.new(_webhook_secret, request.get_data(), 'sha1').hexdigest().encode()
    if not hmac.compare_digest(signature, expected):
        return jsonify({'status': 'error', 'message': 'Invalid WebEx signature'}), 401

    try:
        data = request.json

        # Extract event info
        resource = data.get('resource')
        event = data.get('event')
        event_data = data.get('data', {})

        # Only handle message:created events
        if resource != 'messages' or event != 'created':
            return jsonify({'status': 'ignored', 'reason': 'Not a message event'})

        # Ignore messages from the bot itself
        person_id = event_data.get('personId')
        if _bot.client.is_from_bot(person_id):
            return jsonify({'status': 'ignored', 'reason': 'Message from bot'})

        # Get the full message content (webhook only contains IDs)
        message = _bot.client.get_message(event_data.get('id'))
        if _bot.client.is_from_bot(message.personId):
            return jsonify({'status': 'ignored', 'reason': 'Message from bot'})
        if getattr(message, 'roomType', None) == 'group' and _bot.client.bot_id not in (message.mentionedPeople or []):
            return jsonify({'status': 'ignored', 'reason': 'SkyBot was not mentioned'})
        if not message.personEmail or not message.roomId:
            return jsonify({'status': 'ignored', 'reason': 'Message identity unavailable'})

        # Handle in the background so slow commands (e.g. check sessions) don't
        # outlast WebEx's webhook timeout and trigger retries/duplicate runs.
        threading.Thread(
            target=_run_command,
            kwargs=dict(
                room_id=message.roomId,
                message_id=event_data.get('id'),
                message_text=message.text or '',
                person_email=message.personEmail,
                parent_id=getattr(message, 'parentId', None),
            ),
            daemon=True,
        ).start()

        return jsonify({'status': 'ok'})

    except Exception as e:
        print(f"Webhook error: {e}")
        return jsonify({'status': 'error', 'message': str(e)}), 500
