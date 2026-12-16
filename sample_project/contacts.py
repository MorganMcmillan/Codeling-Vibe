import json

DB = "contacts.json"


def load_contacts():
    try:
        f = open(DB)
        data = json.load(f)
        f.close()
        return data
    except FileNotFoundError:
        return []


def save_contact(name, phone, email=None):
    cs = load_contacts()
    for c in cs:
        if c["name"] == name:
            c["phone"] = phone
            c["email"] = email
            break
    else:
        cs.append({"name": name, "phone": phone, "email": email})
    with open(DB, "w") as f:
        json.dump(cs, f)


def find_contact(name):
    for c in load_contacts():
        if c["name"].lower() == name.lower():
            return c
    return None


def delete_contact(name):
    cs = [c for c in load_contacts() if c["name"] != name]
    with open(DB, "w") as f:
        json.dump(cs, f)
