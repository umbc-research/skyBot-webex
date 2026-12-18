"""
WebEx Webhook Server for SkyBot

Receives incoming messages from WebEx and routes them to the bot.
"""

from flask import Flask, request, jsonify
import logging
import threading

app = Flask(__name__)

# Bot instance (set by main.py on startup)
_bot = None


def set_bot(bot_instance):
    """Set the bot instance for handling commands."""
    global _bot
    _bot = bot_instance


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


@app.route('/webhook', methods=['POST'])
def webhook_handler():
    """
    Handle incoming WebEx webhook events.

    WebEx sends a POST with event data when messages are created.
    We need to fetch the full message content separately (WebEx doesn't include it).
    """
    if _bot is None:
        return jsonify({'status': 'error', 'message': 'Bot not initialized'}), 503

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
        message_id = event_data.get('id')
        room_id = event_data.get('roomId')
        person_email = event_data.get('personEmail')

        # Fetch full message
        message = _bot.client.get_message(message_id)
        message_text = message.text or ''

        # Handle in the background so slow commands (e.g. check sessions) don't
        # outlast WebEx's webhook timeout and trigger retries/duplicate runs.
        threading.Thread(
            target=_run_command,
            kwargs=dict(
                room_id=room_id,
                message_text=message_text,
                person_email=person_email,
                parent_id=getattr(message, 'parentId', None),
            ),
            daemon=True,
        ).start()

        return jsonify({'status': 'ok'})

    except Exception as e:
        print(f"Webhook error: {e}")
        return jsonify({'status': 'error', 'message': str(e)}), 500
