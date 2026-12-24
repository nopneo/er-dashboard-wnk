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
    """ชื่อตามที่เก็บใน HOSxP เมื่อรหัสตรงและบัญชีไม่ถูกปิด · ไม่ผ่าน/ต่อ HOSxP ไม่ได้ = None
    ผู้เรียกต้องใช้ชื่อที่คืนไปเป็นตัวตน ไม่ใช่ชื่อที่พิมพ์

    fetch_one(sql, args) -> dict ของแถวแรก (ว่าง = ไม่พบ) — ใช้ตัวต่อฐานของแอปเอง"""
    if not username or not password or len(username) > 64 or len(password) > 128:
        return None
    given = md5(password)
    try:
        row = fetch_one(SQL, (username,)) or {}
    except Exception as e:  # noqa: BLE001  HOSxP ล่ม/ไม่มีสิทธิ์ → ใช้รหัสของแอปแทน
        log.warning("HOSxP login check failed: %s", type(e).__name__)
        return None
    stored = str(row.get("h") or "").strip().lower()
    # พิมพ์ตัวเล็ก/ใหญ่ต่างกันได้ แต่ตัวตนคือชื่อที่เก็บใน HOSxP เสมอ: พิมพ์ "admin" แล้วเจอ "ADMIN" = เข้าเป็น "ADMIN" ไม่ใช่ admin ของแอป
    name = str(row.get("u") or "")
    same = name.lower() == username.lower()
    if not stored or not same or str(row.get("d") or "").strip().upper() in DISABLED:
        hmac.compare_digest(given, "0" * 32)
        return None
    return name if hmac.compare_digest(given, stored) else None
