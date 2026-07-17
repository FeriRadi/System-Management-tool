import smtplib
import uuid
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from typing import Optional, Tuple


class SmtpEmailSender:
    def __init__(
        self,
        host: str = "localhost",
        port: int = 1025,
        username: Optional[str] = None,
        password: Optional[str] = None,
    ):
        self.host = host
        self.port = port
        self.username = username
        self.password = password

    def send_html_email(
        self,
        to_email: str,
        subject: str,
        from_email: str = "noreply@jira-reminder.local",
        **kwargs,
    ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """
        ارسال ایمیل هوشمند و بازگرداندن تاپل ۳ تایی برای هماهنگی کامل با مکانیسم ردیابی گردش کار
        """
        # تولید شناسه‌های فرضی برای شبیه‌سازی ساختار رهگیری اوت‌لوک در بستر SMTP
        simulated_entry_id = f"SMTP_{uuid.uuid4().hex}"
        simulated_conversation_id = f"CONV_{uuid.uuid4().hex}"
        simulated_conversation_index = "01000000"

        try:
            # استخراج محتوای HTML از آرگومان‌های ارسالی گردش کار
            content_html = (
                kwargs.get("body_html")
                or kwargs.get("html_body")
                or kwargs.get("body")
                or ""
            )

            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            msg["From"] = from_email
            msg["To"] = to_email

            part = MIMEText(content_html, "html", "utf-8")
            msg.attach(part)

            with smtplib.SMTP(self.host, self.port, timeout=10) as server:
                if self.username and self.password:
                    server.login(self.username, self.password)
                server.sendmail(from_email, [to_email], msg.as_string())

            # بازگرداندن تاپل ۳ تایی مورد نیاز گردش کار جهت Unpack شدن موفق
            return (
                simulated_entry_id,
                simulated_conversation_id,
                simulated_conversation_index,
            )

        except Exception as e:
            print(f"[-] Failed to send email via SMTP to {to_email}: {e}")
            # بازگرداندن مقادیر خالی در صورت بروز خطا برای جلوگیری از کرش کل فرآیند
            return None, None, None
