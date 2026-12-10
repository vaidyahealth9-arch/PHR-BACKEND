"""
Firebase Authentication Service for VaidyaOne.
Handles initialization of Firebase Admin SDK and verification of client ID tokens.
"""

import json
import logging
import os
import firebase_admin
from firebase_admin import credentials, auth

logger = logging.getLogger(__name__)

# Track if initialization was successful
_firebase_initialized = False


def _init_firebase() -> None:
    global _firebase_initialized
    if firebase_admin._apps:
        _firebase_initialized = True
        return

    project_id = os.getenv("FIREBASE_PROJECT_ID", "").strip() or None
    options = {"projectId": project_id} if project_id else None

    # 1. Inline JSON credentials (e.g. from GCP Secret Manager)
    cred_json = os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
    if cred_json:
        try:
            cred = credentials.Certificate(json.loads(cred_json))
            firebase_admin.initialize_app(cred, options=options)
            _firebase_initialized = True
            logger.info("Firebase Admin SDK initialized using FIREBASE_SERVICE_ACCOUNT_JSON.")
            return
        except Exception as json_err:
            logger.error(f"Failed to initialize Firebase Admin SDK from FIREBASE_SERVICE_ACCOUNT_JSON: {json_err}")

    # 2. Credential file path (local development)
    cred_path = os.getenv("FIREBASE_SERVICE_ACCOUNT_KEY", "firebase-key.json").strip()
    if cred_path and os.path.exists(cred_path):
        try:
            cred = credentials.Certificate(cred_path)
            firebase_admin.initialize_app(cred, options=options)
            _firebase_initialized = True
            logger.info(f"Firebase Admin SDK initialized using credential file: {cred_path}")
            return
        except ValueError:
            _firebase_initialized = True
            return
        except Exception as cert_err:
            logger.error(f"Failed to initialize Firebase Admin SDK using credential file {cred_path}: {cert_err}")

    # 3. Application Default Credentials (Cloud Run / GCP runtime)
    try:
        firebase_admin.initialize_app(options=options)
        _firebase_initialized = True
        logger.info(
            "Firebase Admin SDK initialized using Application Default Credentials (ADC)"
            + (f" for project {project_id}." if project_id else ".")
        )
    except ValueError:
        _firebase_initialized = True
    except Exception as e:
        logger.warning(
            f"Could not initialize Firebase Admin SDK via ADC: {e}. "
            "Firebase OTP token verification will fail. Please check your credentials."
        )


_init_firebase()


def is_firebase_initialized() -> bool:
    """Returns whether Firebase Admin SDK was initialized successfully."""
    return _firebase_initialized


def verify_firebase_id_token(id_token: str) -> dict | None:
    """
    Verifies a Firebase ID token sent by the client.
    
    Args:
        id_token: The Firebase JWT token string.
        
    Returns:
        dict: The decoded token payload if valid, otherwise None.
    """
    if not _firebase_initialized:
        logger.error("Attempted to verify Firebase ID token, but Firebase Admin SDK is not initialized.")
        return None
        
    try:
        decoded_token = auth.verify_id_token(id_token)
        return decoded_token
    except Exception as e:
        logger.error(f"Firebase ID token verification failed: {e}")
        return None
