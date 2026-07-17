from src.security.password_hashing import hash_password, verify_password


def test_hash_password_produces_hex_hash_and_salt():
    password_hash, salt = hash_password("s3cret!")
    assert len(password_hash) == 64  # sha256 -> 32 bytes -> 64 hex chars
    assert len(salt) == 32  # 16 bytes -> 32 hex chars


def test_verify_password_accepts_correct_password():
    password_hash, salt = hash_password("s3cret!")
    assert verify_password("s3cret!", password_hash, salt) is True


def test_verify_password_rejects_wrong_password():
    password_hash, salt = hash_password("s3cret!")
    assert verify_password("wrong", password_hash, salt) is False


def test_same_password_produces_different_hash_due_to_random_salt():
    hash1, salt1 = hash_password("s3cret!")
    hash2, salt2 = hash_password("s3cret!")
    assert salt1 != salt2
    assert hash1 != hash2
    # But both still verify correctly against their own salt
    assert verify_password("s3cret!", hash1, salt1)
    assert verify_password("s3cret!", hash2, salt2)
