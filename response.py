import hashlib
import hmac
import logging
import os

import requests
from openai import OpenAI

from google_services import get_business_information, get_customer_conversation_id

logger = logging.getLogger(__name__)


# --------------------------------------------------
# 1. META WEBHOOK SIGNATURE VALIDATION
# --------------------------------------------------

def validate_meta_signature(raw_body, signature_header, app_secret):
    if not app_secret or not signature_header:
        return False

    digest = hmac.new(
        app_secret.encode("utf-8"),
        raw_body,
        hashlib.sha256
    ).hexdigest()

    expected_signature = f"sha256={digest}"
    return hmac.compare_digest(signature_header, expected_signature)


# --------------------------------------------------
# 2. EXTRACT INCOMING MESSAGE
# --------------------------------------------------

def extract_message_text(message):
    message_type = message.get("type", "unknown")

    if message_type == "text":
        return message.get("text", {}).get("body", "")

    if message_type == "button":
        button = message.get("button", {})
        return button.get("text") or button.get("payload", "")

    if message_type == "interactive":
        interactive = message.get("interactive", {})
        reply = (
            interactive.get("button_reply")
            or interactive.get("list_reply")
            or {}
        )
        return reply.get("title") or reply.get("id", "")

    return ""


# --------------------------------------------------
# 3. LOG INCOMING MESSAGE
# --------------------------------------------------

def log_incoming_message(message):
    sender = message.get("from", "unknown")
    message_id = message.get("id", "unknown")
    message_type = message.get("type", "unknown")
    timestamp = message.get("timestamp", "unknown")
    content = extract_message_text(message)

    logger.info("========== INCOMING WHATSAPP MESSAGE ==========")
    logger.info("From: %s", sender)
    logger.info("Type: %s", message_type)
    logger.info("Message: %s", content or f"[{message_type} message]")
    logger.info("Message ID: %s", message_id)
    logger.info("Timestamp: %s", timestamp)
    logger.info("================================================")
    return content


# --------------------------------------------------
# 4. GENERATE AI RESPONSE WITH BUSINESS KNOWLEDGE
# --------------------------------------------------

def generate_ai_reply(customer_message, sender, customer_name=""):
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise ValueError("OPENAI_API_KEY is not configured")

    client = OpenAI(
        api_key=api_key,
        timeout=30.0,
        max_retries=1
    )

    conversation_id = get_customer_conversation_id(
        sender,
        client,
        customer_name=customer_name,
    )
    business_information = get_business_information()

    instructions = (
        "You are the WhatsApp customer-service assistant for this business. "
        "Use the BUSINESS INFORMATION below as the authoritative source for "
        "business-specific answers. Do not invent prices, products, services, "
        "policies, availability, addresses, or commitments. If the document "
        "does not contain the answer, clearly say you do not have that "
        "information and ask the customer what is needed for a human follow-up. "
        "Keep replies concise, clear, and suitable for WhatsApp. "
        "Use the customer's conversation history when relevant.\n\n"
        "BUSINESS INFORMATION:\n"
        + business_information
    )

    response = client.responses.create(
        model=os.getenv("OPENAI_MODEL", "gpt-4.1-mini"),
        conversation=conversation_id,
        instructions=instructions,
        input=customer_message,
        max_output_tokens=400,
    )

    ai_reply = response.output_text.strip()
    if not ai_reply:
        raise ValueError("OpenAI returned an empty response")

    logger.info("OpenAI response generated successfully")
    return ai_reply


# --------------------------------------------------
# 5. SEND AI RESPONSE THROUGH WHATSAPP
# --------------------------------------------------

def send_whatsapp_message(recipient, message):
    access_token = os.getenv("WHATSAPP_ACCESS_TOKEN")
    phone_number_id = os.getenv("WHATSAPP_PHONE_NUMBER_ID")
    api_version = os.getenv("WHATSAPP_API_VERSION", "v23.0")

    if not access_token:
        raise ValueError("WHATSAPP_ACCESS_TOKEN is missing")
    if not phone_number_id:
        raise ValueError("WHATSAPP_PHONE_NUMBER_ID is missing")

    url = f"https://graph.facebook.com/{api_version}/{phone_number_id}/messages"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": recipient,
        "type": "text",
        "text": {
            "preview_url": False,
            "body": message,
        },
    }

    response = requests.post(url, headers=headers, json=payload, timeout=15)
    if not response.ok:
        logger.error("WhatsApp API error: %s", response.text[:1000])
        response.raise_for_status()

    logger.info("WhatsApp message sent successfully")
    return response.json()


# --------------------------------------------------
# 6. PROCESS MESSAGE STATUS
# --------------------------------------------------

def log_message_status(status):
    logger.info(
        "WHATSAPP STATUS UPDATE | Status: %s | Recipient: %s | Message ID: %s",
        status.get("status", "unknown"),
        status.get("recipient_id", "unknown"),
        status.get("id", "unknown"),
    )


# --------------------------------------------------
# 7. PROCESS COMPLETE WEBHOOK EVENT
# --------------------------------------------------

def process_webhook_event(payload):
    entries = payload.get("entry", [])
    if not isinstance(entries, list):
        logger.warning("Invalid webhook entry format")
        return

    for entry in entries:
        if not isinstance(entry, dict):
            continue

        changes = entry.get("changes", [])
        if not isinstance(changes, list):
            continue

        for change in changes:
            if not isinstance(change, dict):
                continue

            field = change.get("field", "unknown")
            value = change.get("value", {})
            if not isinstance(value, dict):
                continue

            if field != "messages":
                logger.info("Received webhook field: %s", field)
                continue

            contacts = value.get("contacts", [])
            contact_names = {}
            if isinstance(contacts, list):
                for contact in contacts:
                    if isinstance(contact, dict):
                        profile = contact.get("profile", {})
                        if isinstance(profile, dict):
                            contact_names[contact.get("wa_id", "")] = profile.get("name", "")

            messages = value.get("messages", [])
            if isinstance(messages, list):
                for message in messages:
                    if not isinstance(message, dict):
                        continue

                    try:
                        customer_message = log_incoming_message(message)
                        sender = message.get("from")
                        if not customer_message or not sender:
                            logger.info("Skipping unsupported or empty message")
                            continue

                        customer_name = contact_names.get(sender, "")
                        ai_reply = generate_ai_reply(
                            customer_message,
                            sender,
                            customer_name=customer_name,
                        )
                        send_whatsapp_message(sender, ai_reply)
                        logger.info("AI reply completed for customer %s", sender)

                    except Exception:
                        logger.exception("Failed to process incoming WhatsApp message")

            statuses = value.get("statuses", [])
            if isinstance(statuses, list):
                for status in statuses:
                    if isinstance(status, dict):
                        log_message_status(status)
