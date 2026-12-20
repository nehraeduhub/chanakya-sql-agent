-- Made-up HR data at real scale (2 lakh employees) for trying Sutra AI on PostgreSQL.
-- psql -d yourtestdb -f sample/make_pg_demo.sql      (every name and number is invented)
DROP SCHEMA IF EXISTS hr CASCADE;
CREATE SCHEMA hr;
CREATE TABLE hr.frontiers (frontier_id int PRIMARY KEY, frontier_name varchar(40) NOT NULL);
CREATE TABLE hr.units (unit_id int PRIMARY KEY, unit_name varchar(60) NOT NULL,
  unit_type varchar(10) NOT NULL, frontier_id int NOT NULL REFERENCES hr.frontiers);
COMMENT ON COLUMN hr.units.unit_type IS 'BN battalion, HQ headquarters, TRG training centre';
CREATE TABLE hr.employees (
  irla_no varchar(10) PRIMARY KEY, full_name varchar(80) NOT NULL, rank_code varchar(8) NOT NULL,
  unit_id int NOT NULL REFERENCES hr.units, gender char(1) NOT NULL, date_of_birth date NOT NULL,
  date_of_joining date NOT NULL, home_state varchar(30) NOT NULL, status char(1) NOT NULL,
  mobile_no varchar(10));
COMMENT ON COLUMN hr.employees.status IS 'S serving, R retired, D deceased, V voluntary retirement';
CREATE TABLE hr.leave_applications (
  leave_id bigserial PRIMARY KEY, irla_no varchar(10) NOT NULL REFERENCES hr.employees,
  leave_type varchar(4) NOT NULL, from_date date NOT NULL, to_date date NOT NULL, status char(1) NOT NULL);
COMMENT ON COLUMN hr.leave_applications.status IS 'P pending, A approved, R rejected';
CREATE TABLE hr.postings (
  posting_id bigserial PRIMARY KEY, irla_no varchar(10) NOT NULL REFERENCES hr.employees,
  from_unit_id int REFERENCES hr.units, to_unit_id int NOT NULL REFERENCES hr.units,
  order_date date NOT NULL, posting_type varchar(20) NOT NULL);

INSERT INTO hr.frontiers SELECT i, (ARRAY['Rajasthan','Punjab','Gujarat','Jammu','Kashmir','South Bengal','North Bengal',
  'Guwahati','Tripura','Meghalaya','Mizoram and Cachar','Odisha','Chhattisgarh','Manipur','Western Command'])[i]
  FROM generate_series(1, 15) i;
INSERT INTO hr.units SELECT i,
  CASE WHEN i <= 190 THEN i || ' Battalion' WHEN i <= 220 THEN 'Sector HQ ' || (i - 190) ELSE 'Training Centre ' || (i - 220) END,
  CASE WHEN i <= 190 THEN 'BN' WHEN i <= 220 THEN 'HQ' ELSE 'TRG' END, 1 + (i % 15)
  FROM generate_series(1, 230) i;
SELECT setseed(0.42);
INSERT INTO hr.employees
SELECT lpad((100000 + i)::text, 9, '0'),
  (ARRAY['Amit','Ravi','Suresh','Vikram','Anil','Deepak','Manoj','Rakesh','Sunil','Ajay','Pooja','Neha','Kiran','Sanjay','Rahul'])[1 + floor(random() * 15)::int]
   || ' ' || (ARRAY['Sharma','Singh','Yadav','Kumar','Meena','Choudhary','Verma','Rathore','Gupta','Patel'])[1 + floor(random() * 10)::int],
  (ARRAY['CT','CT','CT','CT','CT','HC','HC','HC','ASI','ASI','SI','INSP','AC','DC','2IC','CO'])[1 + floor(random() * 16)::int],
  1 + floor(random() * 230)::int,
  CASE WHEN random() < 0.07 THEN 'F' ELSE 'M' END,
  date '1966-01-01' + floor(random() * 13000)::int,
  date '1990-01-01' + floor(random() * 12700)::int,
  (ARRAY['Rajasthan','Haryana','Punjab','Uttar Pradesh','Bihar','Gujarat','Madhya Pradesh','West Bengal','Assam','Kerala','Tamil Nadu','Maharashtra'])[1 + floor(random() * 12)::int],
  (ARRAY['S','S','S','S','S','S','S','S','S','R','V','D'])[1 + floor(random() * 12)::int],
  '9' || lpad(floor(random() * 999999999)::text, 9, '0')
FROM generate_series(1, 200000) i;
INSERT INTO hr.leave_applications (irla_no, leave_type, from_date, to_date, status)
SELECT e.irla_no, (ARRAY['EL','CL','ML','HPL'])[1 + floor(random() * 4)::int], d, d + 1 + floor(random() * 30)::int,
  (ARRAY['A','A','A','A','A','A','P','P','R'])[1 + floor(random() * 9)::int]
FROM hr.employees e, LATERAL (SELECT date '2024-01-01' + floor(random() * 1080)::int AS d FROM generate_series(1, 3)) g
WHERE e.status = 'S';
INSERT INTO hr.postings (irla_no, from_unit_id, to_unit_id, order_date, posting_type)
SELECT irla_no, 1 + floor(random() * 230)::int, unit_id, date '2020-01-01' + floor(random() * 2500)::int,
  (ARRAY['Routine','Routine','Routine','Medical Posting','Compassionate','Promotion'])[1 + floor(random() * 6)::int]
FROM hr.employees, generate_series(1, 2);
CREATE INDEX ON hr.employees (unit_id);
CREATE INDEX ON hr.leave_applications (irla_no);
CREATE INDEX ON hr.postings (irla_no);
ANALYZE;
