import gspread
import smtplib
import json
import os
from email.message import EmailMessage
from flask import Flask, request, jsonify, render_template, redirect, url_for, flash
from flask_login import LoginManager, login_user, current_user, login_required, logout_user
from models import db, User
from google.oauth2.service_account import Credentials
import gspread.exceptions # Import exceptions to handle them specifically

app = Flask(__name__)
app.config['SECRET_KEY'] = 'mysecretkey' 
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///database.db'

db.init_app(app)
login_manager = LoginManager(app)
login_manager.login_view = 'login'

# --- CONFIGURATION ---
SERVICE_ACCOUNT_FILE = 'credentials.json' 
SCOPE = ["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"]

# --- AUTOMATIC EMAIL LOADER ---
try:
    with open(SERVICE_ACCOUNT_FILE) as f:
        creds_data = json.load(f)
        BOT_EMAIL = creds_data.get('client_email')
except Exception as e:
    BOT_EMAIL = "Error: credentials.json missing or invalid"

@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))

# --- HELPERS ---
def is_checked(value):
    if value is True: return True
    if value is False: return False
    return str(value).upper().strip() in ['TRUE', '1', 'YES', 'ON']

def get_fuzzy_key(row_keys, target):
    for key in row_keys:
        if str(key).strip().lower() == target.lower():
            return key
    return None

# --- ROUTES ---
@app.route('/')
def home():
    return redirect(url_for('dashboard')) if current_user.is_authenticated else redirect(url_for('login'))

@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        username = request.form.get('username')
        if User.query.filter_by(username=username).first():
            flash('Username taken', 'danger')
            return redirect(url_for('register'))
        
        user = User(
            username=username, 
            password=request.form.get('password'), 
            gmail_address=request.form.get('gmail'), 
            app_password=request.form.get('app_password')
        )
        db.session.add(user)
        db.session.commit()
        login_user(user)
        return redirect(url_for('dashboard'))
    return render_template('register.html')

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        user = User.query.filter_by(username=request.form.get('username')).first()
        if user and user.password == request.form.get('password'):
            login_user(user)
            return redirect(url_for('dashboard'))
        flash('Invalid credentials', 'danger')
    return render_template('login.html')

@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('login'))

@app.route('/dashboard')
@login_required
def dashboard():
    return render_template('dashboard.html', bot_email=BOT_EMAIL, name=current_user.username)

# --- DEBUGGED CONTACTS ROUTE ---
@app.route('/get_contacts', methods=['POST'])
@login_required
def get_contacts():
    # Wrapping everything in try/except to catch the 500 error source
    try:
        data = request.json
        sheet_url = data.get('sheet_url')

        if not os.path.exists(SERVICE_ACCOUNT_FILE):
            return jsonify({"error": "Missing 'credentials.json' file on server."}), 500

        # Authenticate
        creds = Credentials.from_service_account_file(SERVICE_ACCOUNT_FILE, scopes=SCOPE)
        client = gspread.authorize(creds)

        # Open Sheet - Specific Error Handling
        try:
            sheet = client.open_by_url(sheet_url).sheet1
        except gspread.exceptions.APIError as e:
            err_msg = str(e)
            if "403" in err_msg:
                return jsonify({"error": "PERMISSION DENIED: Did you enable the 'Google Sheets API' in Cloud Console? Or did you forget to share the sheet with the bot email?"}), 500
            if "404" in err_msg:
                return jsonify({"error": "NOT FOUND: Check your URL. Is the sheet deleted?"}), 500
            raise e # Raise other API errors to the main block
        except gspread.exceptions.NoValidUrlKeyFound:
            return jsonify({"error": "INVALID URL: Please copy the full link from your browser."}), 500

        # Get Data
        records = sheet.get_all_records()
        if not records:
            return jsonify({"error": "Sheet is empty! Please add headers (Name, Email, Select) in Row 1."}), 400

        # Find Columns
        keys = list(records[0].keys())
        select_key = get_fuzzy_key(keys, "select")
        name_key = get_fuzzy_key(keys, "name")
        status_key = get_fuzzy_key(keys, "status")

        if not select_key:
            return jsonify({"error": f"Column 'Select' not found. Found: {keys}"}), 400

        contacts = []
        for r in records:
            if is_checked(r.get(select_key)) and str(r.get(status_key, '')).lower() != 'sent':
                contacts.append(r.get(name_key, 'Valued Contact'))

        return jsonify({"count": len(contacts), "names": contacts})

    except Exception as e:
        # This prints the EXACT error to your terminal so you can see it
        print(f"############# SERVER ERROR #############")
        print(e)
        print(f"########################################")
        return jsonify({"error": f"System Error: {str(e)}"}), 500

@app.route('/send_emails', methods=['POST'])
@login_required
def send_emails():
    # Same simplified logic for sending
    try:
        data = request.json
        creds = Credentials.from_service_account_file(SERVICE_ACCOUNT_FILE, scopes=SCOPE)
        client = gspread.authorize(creds)
        sheet = client.open_by_url(data.get('sheet_url')).sheet1
        records = sheet.get_all_records()
        
        keys = list(records[0].keys())
        select_key = get_fuzzy_key(keys, "select")
        email_key = get_fuzzy_key(keys, "email")
        status_key = get_fuzzy_key(keys, "status")
        name_key = get_fuzzy_key(keys, "name")

        if not select_key or not email_key:
            return jsonify({"error": "Missing 'Select' or 'Email' column"}), 400

        server = smtplib.SMTP_SSL('smtp.gmail.com', 465)
        server.login(current_user.gmail_address, current_user.app_password)
        
        count = 0
        header = sheet.row_values(1) # For updating cells by index

        for i, row in enumerate(records):
            if is_checked(row.get(select_key)) and str(row.get(status_key)).lower() != 'sent':
                if row.get(email_key):
                    msg = EmailMessage()
                    msg.set_content(data.get('body').replace('{name}', str(row.get(name_key, ''))))
                    msg['Subject'] = data.get('subject')
                    msg['From'] = current_user.gmail_address
                    msg['To'] = row.get(email_key)
                    server.send_message(msg)
                    
                    # Update Sheet (Try/Except to ignore errors during update)
                    try:
                        sheet.update_cell(i+2, header.index(status_key)+1, "Sent")
                        sheet.update_cell(i+2, header.index(select_key)+1, "FALSE")
                    except: pass
                    count += 1
        
        server.quit()
        return jsonify({"message": f"Sent {count} emails!"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

if __name__ == '__main__':
    with app.app_context():
        db.create_all()
    app.run(debug=True)