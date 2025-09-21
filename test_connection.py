import mysql.connector

conn = mysql.connector.connect(
    host="127.0.0.1",
    user="root",
    password="anshika@1410",
    database="testdb"
)

cursor = conn.cursor()
cursor.execute("SHOW TABLES;")
print(cursor.fetchall())
conn.close()
