"""Creates sample/demo.db, a small made-up HR database for trying Chanakya.

All names and numbers are invented. Run:  python3 sample/make_sample_db.py [path]
"""

import random
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path

path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).with_name("demo.db")
if path.exists():
    path.unlink()
rnd = random.Random(42)
con = sqlite3.connect(path)
con.executescript("""
CREATE TABLE units (
  unit_id INTEGER PRIMARY KEY,
  unit_name TEXT NOT NULL,
  sector TEXT NOT NULL,
  location TEXT NOT NULL
);
CREATE TABLE personnel (
  irla_no TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  rank TEXT NOT NULL,
  unit_id INTEGER NOT NULL REFERENCES units(unit_id),
  date_of_joining TEXT NOT NULL,
  home_state TEXT NOT NULL,
  status TEXT NOT NULL            -- 'S' serving, 'R' retired, 'T' transferred out
);
CREATE TABLE leave_applications (
  leave_id INTEGER PRIMARY KEY,
  irla_no TEXT NOT NULL REFERENCES personnel(irla_no),
  leave_type TEXT NOT NULL,       -- EL earned, CL casual, ML medical
  from_date TEXT NOT NULL,
  to_date TEXT NOT NULL,
  status TEXT NOT NULL            -- 'P' pending, 'A' approved, 'R' rejected
);
CREATE TABLE courses (
  course_id INTEGER PRIMARY KEY,
  irla_no TEXT NOT NULL REFERENCES personnel(irla_no),
  course_name TEXT NOT NULL,
  institute TEXT NOT NULL,
  start_date TEXT NOT NULL,
  result TEXT                     -- 'Pass', 'Fail' or NULL if ongoing
);
""")
units = [(1, "Alpha Battalion", "North", "Sector HQ A"), (2, "Bravo Battalion", "North", "Sector HQ A"),
         (3, "Charlie Battalion", "West", "Sector HQ B"), (4, "Delta Battalion", "West", "Sector HQ B"),
         (5, "Signals Wing", "HQ", "Force HQ"), (6, "IT Wing", "HQ", "Force HQ")]
con.executemany("INSERT INTO units VALUES (?,?,?,?)", units)
first = ["Amit", "Ravi", "Suresh", "Vikram", "Anil", "Deepak", "Manoj", "Rakesh", "Sunil", "Ajay",
         "Pooja", "Neha", "Kiran", "Sanjay", "Rahul", "Arjun", "Mohit", "Naveen", "Prakash", "Gaurav"]
last = ["Sharma", "Singh", "Yadav", "Kumar", "Meena", "Choudhary", "Verma", "Rathore", "Gupta", "Patel"]
ranks = ["Constable", "Head Constable", "ASI", "SI", "Inspector", "Assistant Commandant"]
states = ["Rajasthan", "Haryana", "Punjab", "Uttar Pradesh", "Bihar", "Gujarat", "Madhya Pradesh"]
people = []
for i in range(1, 201):
    irla = f"{10000 + i}"
    doj = date(2000, 1, 1) + timedelta(days=rnd.randint(0, 8800))
    status = rnd.choices(["S", "R", "T"], [85, 8, 7])[0]
    people.append((irla, f"{rnd.choice(first)} {rnd.choice(last)}", rnd.choices(ranks, [40, 25, 12, 10, 8, 5])[0],
                   rnd.randint(1, 6), doj.isoformat(), rnd.choice(states), status))
con.executemany("INSERT INTO personnel VALUES (?,?,?,?,?,?,?)", people)
lid = 0
for p in people:
    for _ in range(rnd.randint(0, 4)):
        lid += 1
        start = date(2025, 1, 1) + timedelta(days=rnd.randint(0, 700))
        con.execute("INSERT INTO leave_applications VALUES (?,?,?,?,?,?)",
                    (lid, p[0], rnd.choice(["EL", "CL", "ML"]), start.isoformat(),
                     (start + timedelta(days=rnd.randint(1, 30))).isoformat(),
                     rnd.choices(["P", "A", "R"], [20, 70, 10])[0]))
cid = 0
courses = [("Basic Cyber Security", "CSWT"), ("Network Administration", "CSWT"),
           ("Weapons Training", "STC"), ("Leadership Course", "Academy")]
for p in rnd.sample(people, 80):
    cid += 1
    cn, inst = rnd.choice(courses)
    con.execute("INSERT INTO courses VALUES (?,?,?,?,?,?)",
                (cid, p[0], cn, inst, (date(2024, 1, 1) + timedelta(days=rnd.randint(0, 900))).isoformat(),
                 rnd.choice(["Pass", "Pass", "Pass", "Fail", None])))
con.commit()
con.close()
print(f"Sample database written to {path}")
