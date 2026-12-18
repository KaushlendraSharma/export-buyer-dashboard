import re
import sqlite3
import smtplib
from email.message import EmailMessage
from io import BytesIO
from datetime import datetime

import pandas as pd
import requests
import streamlit as st
from bs4 import BeautifulSoup
from email_validator import validate_email, EmailNotValidError

DB = "leads.db"

st.set_page_config(page_title="Export Buyer Dashboard", layout="wide")


# ---------- database ----------

def get_conn():
    conn = sqlite3.connect(DB)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS leads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT,
            phone TEXT,
            email TEXT,
            website TEXT,
            address TEXT,
            city TEXT,
            product TEXT,
            buyer_type TEXT,
            email_valid TEXT,
            source TEXT,
            emailed INTEGER DEFAULT 0,
            emailed_on TEXT,
            added_on TEXT
        )
    """)
    return conn


def is_duplicate(conn, email, website, name, phone):
    cur = conn.cursor()
    if email:
        cur.execute("SELECT id FROM leads WHERE lower(email)=?", (email.lower(),))
        if cur.fetchone():
            return True
    if website:
        cur.execute("SELECT id FROM leads WHERE lower(website)=?", (website.lower(),))
        if cur.fetchone():
            return True
    if name and phone:
        cur.execute("SELECT id FROM leads WHERE lower(name)=? AND phone=?", (name.lower(), phone))
        if cur.fetchone():
            return True
    return False


def add_lead(lead):
    conn = get_conn()
    email = (lead.get("email") or "").strip()
    website = (lead.get("website") or "").strip()
    name = (lead.get("name") or "").strip()
    phone = (lead.get("phone") or "").strip()

    if is_duplicate(conn, email, website, name, phone):
        conn.close()
        return False

    conn.execute(
        "INSERT INTO leads (name, phone, email, website, address, city, product, source, added_on) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (name, phone, email, website, lead.get("address", ""), lead.get("city", ""),
         lead.get("product", ""), lead.get("source", ""), datetime.now().strftime("%Y-%m-%d %H:%M")),
    )
    conn.commit()
    conn.close()
    return True


def load_leads():
    conn = get_conn()
    df = pd.read_sql("SELECT * FROM leads ORDER BY id DESC", conn)
    conn.close()
    return df


def update_lead(lead_id, col, value):
    conn = get_conn()
    conn.execute(f"UPDATE leads SET {col}=? WHERE id=?", (value, lead_id))
    conn.commit()
    conn.close()


# ---------- buyer search (Google Places API) ----------

def search_places(query, api_key):
    url = "https://places.googleapis.com/v1/places:searchText"
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": "places.displayName,places.formattedAddress,"
                            "places.nationalPhoneNumber,places.websiteUri",
    }
    r = requests.post(url, json={"textQuery": query}, headers=headers, timeout=20)
    r.raise_for_status()
    results = []
    for p in r.json().get("places", []):
        results.append({
            "name": p.get("displayName", {}).get("text", ""),
            "address": p.get("formattedAddress", ""),
            "phone": p.get("nationalPhoneNumber", ""),
            "website": p.get("websiteUri", ""),
        })
    return results


# ---------- email extraction from website ----------

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
BAD_ENDINGS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg")


def find_email(website):
    if not website:
        return ""
    base = website.rstrip("/")
    pages = [base, base + "/contact", base + "/contact-us", base + "/pages/contact"]
    for page in pages:
        try:
            r = requests.get(page, timeout=8, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code != 200:
                continue
            soup = BeautifulSoup(r.text, "html.parser")

            for a in soup.select('a[href^="mailto:"]'):
                mail = a["href"].replace("mailto:", "").split("?")[0].strip()
                if mail:
                    return mail

            for mail in EMAIL_RE.findall(soup.get_text(" ")):
                if not mail.lower().endswith(BAD_ENDINGS):
                    return mail
        except requests.RequestException:
            continue
    return ""


# ---------- email validation ----------

def check_email(email):
    if not email:
        return "No email"
    try:
        validate_email(email, check_deliverability=True)
        return "Valid"
    except EmailNotValidError:
        return "Invalid"


# ---------- buyer classification ----------

BUSINESS_WORDS = ["inc", "llc", "ltd", "co.", "store", "shop", "showroom", "decor", "home",
                  "furniture", "wholesale", "import", "distributor", "gallery", "boutique",
                  "wellness", "spa", "yoga", "studio", "market", "trading", "company"]


def classify_simple(name, website):
    text = f"{name} {website}".lower()
    for w in BUSINESS_WORDS:
        if w in text:
            return "Business Buyer"
    return "Individual"


def classify_gemini(name, website, address, gemini_key):
    from google import genai
    client = genai.Client(api_key=gemini_key)
    prompt = (
        "Classify this lead for an Indian export company selling home decor items.\n"
        f"Name: {name}\nWebsite: {website}\nAddress: {address}\n"
        "Reply with only one of these: Business Buyer, Individual"
    )
    res = client.models.generate_content(model="gemini-2.5-flash", contents=prompt)
    answer = (res.text or "").strip()
    return "Business Buyer" if "business" in answer.lower() else "Individual"


# ---------- email sending (Gmail) ----------

def send_mail(gmail, app_pass, to, subject, body, pdf_file=None):
    msg = EmailMessage()
    msg["From"] = gmail
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    if pdf_file is not None:
        msg.add_attachment(pdf_file.getvalue(), maintype="application",
                           subtype="pdf", filename=pdf_file.name)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(gmail, app_pass)
        s.send_message(msg)


# ---------- sidebar settings ----------

st.sidebar.title("Settings")
places_key = st.sidebar.text_input("Google Places API key", type="password")
gemini_key = st.sidebar.text_input("Gemini API key (optional)", type="password")
gmail_id = st.sidebar.text_input("Gmail address")
gmail_pass = st.sidebar.text_input("Gmail app password", type="password")

st.title("Export Buyer Finder Dashboard")
st.caption("Find international buyers, clean the data and send outreach emails")

tab1, tab2, tab3, tab4, tab5 = st.tabs(
    ["Search Buyers", "Upload Leads", "Leads Database", "Send Emails", "Reports"]
)

# ---------- tab 1: search ----------

with tab1:
    st.subheader("Search buyers on Google Maps")
    c1, c2, c3 = st.columns(3)
    product = c1.text_input("Product", "singing bowls")
    btype = c2.selectbox("Buyer type", ["home decor showroom", "wellness store", "importer",
                                        "wholesaler", "gift shop", "yoga studio"])
    city = c3.text_input("City, State", "Houston, Texas")
    get_emails = st.checkbox("Also find emails from their websites (slower)", value=True)

    if st.button("Search"):
        if not places_key:
            st.error("Enter Google Places API key in the sidebar first")
        else:
            query = f"{product} {btype} in {city}"
            try:
                with st.spinner(f"Searching: {query}"):
                    found = search_places(query, places_key)
            except requests.RequestException as e:
                st.error(f"Search failed: {e}")
                found = []

            added, skipped = 0, 0
            bar = st.progress(0)
            for i, p in enumerate(found):
                if get_emails:
                    p["email"] = find_email(p["website"])
                p["city"] = city
                p["product"] = product
                p["source"] = "Google Maps"
                if add_lead(p):
                    added += 1
                else:
                    skipped += 1
                bar.progress((i + 1) / len(found))

            st.success(f"Found {len(found)} places. Added {added}, skipped {skipped} duplicates.")
            if found:
                st.dataframe(pd.DataFrame(found), width="stretch")

# ---------- tab 2: upload / manual ----------

with tab2:
    st.subheader("Upload leads from CSV / Excel")
    st.write("Columns: name, phone, email, website, address, city, product")
    up = st.file_uploader("Choose file", type=["csv", "xlsx"])
    src = st.text_input("Source of this data", "LinkedIn / Directory")
    if up is not None and st.button("Import file"):
        df = pd.read_csv(up) if up.name.endswith(".csv") else pd.read_excel(up)
        df.columns = [c.strip().lower() for c in df.columns]
        df = df.fillna("")
        added, skipped = 0, 0
        for _, row in df.iterrows():
            lead = {k: str(row.get(k, "")) for k in
                    ["name", "phone", "email", "website", "address", "city", "product"]}
            lead["source"] = src
            if add_lead(lead):
                added += 1
            else:
                skipped += 1
        st.success(f"Added {added} leads, skipped {skipped} duplicates")

    st.divider()
    st.subheader("Add one lead manually")
    with st.form("manual"):
        m1, m2 = st.columns(2)
        name = m1.text_input("Name / Company")
        phone = m2.text_input("Phone")
        email = m1.text_input("Email")
        website = m2.text_input("Website")
        mcity = m1.text_input("City")
        msrc = m2.selectbox("Source", ["LinkedIn", "Google", "ImportYeti", "Trade show",
                                       "Yellow Pages", "Cold call", "Other"])
        if st.form_submit_button("Add lead"):
            ok = add_lead({"name": name, "phone": phone, "email": email, "website": website,
                           "city": mcity, "source": msrc})
            if ok:
                st.success("Lead added")
            else:
                st.warning("This lead already exists")

# ---------- tab 3: database ----------

with tab3:
    st.subheader("All leads")
    leads = load_leads()

    b1, b2, b3 = st.columns(3)
    if b1.button("Validate emails"):
        for _, r in leads.iterrows():
            update_lead(r["id"], "email_valid", check_email(r["email"]))
        st.success("Emails checked")
        st.rerun()

    if b2.button("Classify buyers"):
        bar = st.progress(0)
        for i, (_, r) in enumerate(leads.iterrows()):
            try:
                if gemini_key:
                    t = classify_gemini(r["name"], r["website"], r["address"], gemini_key)
                else:
                    t = classify_simple(r["name"], r["website"])
            except Exception:
                t = classify_simple(r["name"], r["website"])
            update_lead(r["id"], "buyer_type", t)
            bar.progress((i + 1) / len(leads))
        st.success("Classification done" + ("" if gemini_key else " (keyword method, no Gemini key)"))
        st.rerun()

    if b3.button("Remove invalid emails"):
        conn = get_conn()
        conn.execute("UPDATE leads SET email='' WHERE email_valid='Invalid'")
        conn.commit()
        conn.close()
        st.success("Invalid emails removed")
        st.rerun()

    search = st.text_input("Filter by name or city")
    show = leads
    if search:
        s = search.lower()
        show = leads[leads["name"].str.lower().str.contains(s, na=False) |
                     leads["city"].str.lower().str.contains(s, na=False)]
    st.dataframe(show, width="stretch", hide_index=True)

    if not leads.empty:
        del_id = st.number_input("Delete lead by ID", min_value=0, step=1)
        if st.button("Delete"):
            conn = get_conn()
            conn.execute("DELETE FROM leads WHERE id=?", (int(del_id),))
            conn.commit()
            conn.close()
            st.rerun()

# ---------- tab 4: send emails ----------

with tab4:
    st.subheader("Send outreach email")
    leads = load_leads()
    ready = leads[(leads["email"] != "") & (leads["emailed"] == 0) &
                  (leads["email_valid"] != "Invalid")]
    only_biz = st.checkbox("Only Business Buyers", value=True)
    if only_biz:
        ready = ready[ready["buyer_type"] == "Business Buyer"]
    st.write(f"Leads ready to email: **{len(ready)}**")

    subject = st.text_input("Subject", "Handmade Singing Bowls & Home Decor from India")
    body = st.text_area("Message", height=220, value=(
        "Hello {name},\n\n"
        "We are an export company from India supplying handmade singing bowls and "
        "home decor items. I came across your store and thought our products could be "
        "a good fit for your customers.\n\n"
        "Please find our product presentation attached. We can share prices, samples "
        "and MOQ details on request.\n\n"
        "Regards,\n[Your Name]\n[Company Name]\n[Phone]\n\n"
        "If you don't want to receive emails from us, just reply 'unsubscribe'."
    ))
    pdf = st.file_uploader("Attach product presentation (PDF)", type=["pdf"])
    limit = st.slider("Max emails in one go (keep low to avoid spam)", 1, 30, 10)
    test_to = st.text_input("Send a test email to (your own email)")

    c1, c2 = st.columns(2)
    if c1.button("Send test email"):
        if not (gmail_id and gmail_pass and test_to):
            st.error("Fill Gmail details in sidebar and test email")
        else:
            try:
                send_mail(gmail_id, gmail_pass, test_to, subject,
                          body.replace("{name}", "Test"), pdf)
                st.success("Test email sent")
            except Exception as e:
                st.error(f"Failed: {e}")

    if c2.button("Send to leads"):
        if not (gmail_id and gmail_pass):
            st.error("Fill Gmail details in sidebar")
        else:
            sent = 0
            for _, r in ready.head(limit).iterrows():
                try:
                    send_mail(gmail_id, gmail_pass, r["email"], subject,
                              body.replace("{name}", r["name"] or "there"), pdf)
                    update_lead(r["id"], "emailed", 1)
                    update_lead(r["id"], "emailed_on", datetime.now().strftime("%Y-%m-%d %H:%M"))
                    sent += 1
                except Exception as e:
                    st.warning(f"Could not send to {r['email']}: {e}")
            st.success(f"Sent {sent} emails")

    st.divider()
    st.subheader("Email history")
    hist = load_leads()
    st.dataframe(hist[hist["emailed"] == 1][["name", "email", "city", "emailed_on"]],
                 width="stretch", hide_index=True)

# ---------- tab 5: reports ----------

with tab5:
    st.subheader("Summary")
    leads = load_leads()
    k1, k2, k3, k4, k5 = st.columns(5)
    k1.metric("Total leads", len(leads))
    k2.metric("With email", int((leads["email"] != "").sum()) if not leads.empty else 0)
    k3.metric("With phone", int((leads["phone"] != "").sum()) if not leads.empty else 0)
    k4.metric("Business buyers", int((leads["buyer_type"] == "Business Buyer").sum()) if not leads.empty else 0)
    k5.metric("Emails sent", int(leads["emailed"].sum()) if not leads.empty else 0)

    if not leads.empty:
        g1, g2 = st.columns(2)
        g1.write("Leads by city")
        g1.bar_chart(leads["city"].replace("", "Unknown").value_counts())
        g2.write("Leads by source")
        g2.bar_chart(leads["source"].replace("", "Unknown").value_counts())

        out = BytesIO()
        leads.to_excel(out, index=False)
        st.download_button("Download all leads (Excel)", out.getvalue(),
                           file_name="buyer_leads.xlsx")
