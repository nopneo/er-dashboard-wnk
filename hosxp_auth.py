"""ตรวจรหัสผ่านกับบัญชี HOSxP (ตาราง opduser) — ใช้รหัสเดียวกับโปรแกรม HOSxP เข้าแอปจากเครื่องใน รพ.

opduser.passweb = MD5 (hex) ของรหัส HOSxP · ดึงเฉพาะ hash ของ user นั้นมาเทียบในแอป (อ่านอย่างเดียว ไม่เขียน HOSxP)
ไม่ส่งรหัสผ่านไปฐานข้อมูล ไม่บันทึกรหัสผ่านที่ใด · ตรวจสดทุกครั้งที่ login → เปลี่ยนรหัสใน HOSxP แล้วมีผลทันที
เปลี่ยนรหัสในแอปไม่กระทบ HOSxP · บัญชีที่ปิดใน HOSxP (account_disable = Y) ใช้ไม่ได้
ผู้ใช้ฐานข้อมูลของแอปต้องมีสิทธิ์ SELECT ตาราง hos.opduser
"""
import hashlib
import hmac
import logging

log = logging.getLogger(__name__)

SQL = "select loginname as u, passweb as h, account_disable as d from opduser where loginname = %s limit 1"
DISABLED = {"Y", "1", "T", "TRUE"}


def md5(password):
    try:
        raw = password.encode("tis-620")     # HOSxP เก็บข้อความเป็น tis-620
    except UnicodeEncodeError:
        raw = password.encode("utf-8")
    return hashlib.md5(raw).hexdigest()


def check(username, password, fetch_one):
    """True เมื่อรหัสตรงกับ opduser ของ username นี้และบัญชีไม่ถูกปิด · ต่อ HOSxP ไม่ได้ = False

    fetch_one(sql, args) -> dict ของแถวแรก (ว่าง = ไม่พบ) — ใช้ตัวต่อฐานของแอปเอง"""
    if not username or not password or len(username) > 64 or len(password) > 128:
        return False
    given = md5(password)
    try:
        row = fetch_one(SQL, (username,)) or {}
    except Exception as e:  # noqa: BLE001  HOSxP ล่ม/ไม่มีสิทธิ์ → ใช้รหัสของแอปแทน
        log.warning("HOSxP login check failed: %s", type(e).__name__)
        return False
    stored = str(row.get("h") or "").strip().lower()
    # loginname ต้องตรงทุกตัวอักษร (ฐาน HOSxP เทียบแบบไม่สนตัวพิมพ์: "admin" จะไปเจอบัญชี "ADMIN" ของคนอื่น)
    same = str(row.get("u") or "") == username
    if not stored or not same or str(row.get("d") or "").strip().upper() in DISABLED:
        hmac.compare_digest(given, "0" * 32)
        return False
    return hmac.compare_digest(given, stored)
