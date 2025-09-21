import os
import re
import streamlit as st
import pandas as pd
import mysql.connector
import mysql.connector.pooling
from typing import Dict, Tuple, List, Any, Optional
from contextlib import contextmanager
import logging
from datetime import datetime
import time
import hashlib
import io
import ast

from langchain_openai import ChatOpenAI, OpenAIEmbeddings
from langchain_community.utilities import SQLDatabase
from langchain_community.agent_toolkits import SQLDatabaseToolkit
from langchain_community.vectorstores import FAISS
from langchain.agents.agent_toolkits import create_retriever_tool
from langgraph.prebuilt import create_react_agent
from langgraph.checkpoint.memory import MemorySaver
from typing_extensions import TypedDict
from urllib.parse import quote_plus 

from dotenv import load_dotenv
# Load environment variables
load_dotenv()

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler('hoppjobs_app.log'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

# Constants
ALLOWED_TABLES = {
    'candidate_leads', 'companies', 'contacts', 'job_candidates',
    'tasks', 'users', 'candidates', 'jobs', 'candidate_evaluations', 
    'job_evaluations', 'user_roles', 'organizations'
}

MAX_QUERY_LENGTH = 5000  # characters
QUERY_TIMEOUT = 30  # seconds
CACHE_TTL = 3600  # 1 hour

# Custom Exceptions
class QueryTimeoutError(Exception):
    pass

class QueryValidationError(Exception):
    pass

# TypedDict for state management
class State(TypedDict):
    question: str
    query: str
    result: str
    answer: str
    messages: List[Any]

# Database Manager with connection pooling
class DatabaseManager:
    def __init__(self):
        self.db_config = {
            'host': os.getenv('DB_HOST', 'mysql.dev'),
            'user': os.getenv('DB_USER', 'root'),
            'password': os.getenv('DB_PASSWORD', 'example'),
            'database': os.getenv('DB_DATABASE', 'hoppjobs'),
            'port': int(os.getenv('DB_PORT', 3306)),
            'pool_name': 'hoppjobs_pool',
            'pool_size': 15
        }
        
        # Initialize connection pool
        try:
            self.pool = mysql.connector.pooling.MySQLConnectionPool(**self.db_config)
            logger.info("Database connection pool initialized")
        except Exception as e:
            logger.error(f"Database pool initialization failed: {e}")
            raise

        encoded_password = quote_plus(self.db_config['password'])

        # Construct SQLAlchemy connection string
        self._connection_string = (
            f"mysql+pymysql://{self.db_config['user']}:{encoded_password}"
            f"@{self.db_config['host']}:{self.db_config['port']}/{self.db_config['database']}"
        )
        
        self._cached_schemas = {}
        self.sql_db = self._initialize_sqlalchemy()

    def _initialize_sqlalchemy(self):
        try:
            db = SQLDatabase.from_uri(
                self._connection_string,
                engine_args={
                    'pool_size': 10,
                    'max_overflow': 5,
                    'pool_timeout': 30,
                    'pool_recycle': 3600
                }
            )
            logger.info("SQLAlchemy connection established")
            return db
        except Exception as e:
            logger.error(f"SQLAlchemy connection failed: {e}")
            raise

    @contextmanager
    def get_connection(self):
        conn = self.pool.get_connection()
        conn.timeout = QUERY_TIMEOUT
        try:
            yield conn
        except mysql.connector.errors.OperationalError as e:
            if "timeout" in str(e).lower():
                raise QueryTimeoutError("Database query timed out")
            raise
        except Exception as e:
            logger.error(f"Database error: {e}")
            raise
        finally:
            conn.close()

    def get_sqlalchemy_db(self) -> SQLDatabase:
        return self.sql_db

    def get_table_schemas(self):
        """Fixed: Removed @st.cache_data decorator and made it a regular method"""
        if not self._cached_schemas:
            try:
                tables = self.sql_db.get_table_names()
                self._cached_schemas = {
                    tbl: self.sql_db.get_table_info([tbl]) 
                    for tbl in tables 
                    if tbl in ALLOWED_TABLES
                }
                logger.info("Cached table schemas")
            except Exception as e:
                logger.error(f"Failed to load schemas: {e}")
        return self._cached_schemas

    def execute_query(self, query: str, params=None) -> Tuple[bool, List[Dict], str]:
        try:
            # Validate query first
            is_valid, validation_msg = self.validate_query(query)
            if not is_valid:
                return False, [], validation_msg

            with self.get_connection() as conn:
                cur = conn.cursor(dictionary=True)
                
                start_time = time.time()
                cur.execute(query, params or ())
                execution_time = time.time() - start_time
                
                rows = cur.fetchall()
                logger.info(f"Query executed in {execution_time:.2f}s: {query[:200]}...")
                
                # Track performance metrics
                if execution_time > 2.0:
                    logger.warning(f"Slow query ({execution_time:.2f}s): {query[:200]}...")
                
                return True, rows, f"{cur.rowcount} rows returned"
                
        except QueryTimeoutError:
            logger.error(f"Query timed out: {query[:200]}...")
            return False, [], "Query timed out"
        except mysql.connector.Error as e:
            logger.error(f"MySQL Error {e.errno}: {e.msg}")
            return False, [], f"Database Error: {e.msg}"
        except Exception as e:
            logger.error(f"Unexpected error: {str(e)}")
            return False, [], f"Error: {str(e)}"

    def validate_query(self, query: str) -> Tuple[bool, str]:
        """Fixed: Improved table detection logic"""
        try:
            # Basic checks
            if not query or len(query) > MAX_QUERY_LENGTH:
                return False, "Invalid query length"
            
            query_upper = query.upper().strip()
            
            # Block dangerous operations
            blocked_keywords = [
                'INSERT', 'UPDATE', 'DELETE', 'DROP', 'ALTER', 
                'CREATE', 'GRANT', 'TRUNCATE', 'EXEC', 'REPLACE',
                'MERGE', 'LOCK', 'UNLOCK', 'SHUTDOWN'
            ]
            if any(re.search(rf'\b{kw}\b', query_upper) for kw in blocked_keywords):
             return False, "Modification queries not allowed"
            
            # Only allow SELECT queries
            if not query_upper.startswith('SELECT'):
                return False, "Only SELECT queries are permitted"
            
            # Fixed: Improved table detection logic
            used_tables = []
            query_words = re.findall(r'\b\w+\b', query_upper)
            
            for table in ALLOWED_TABLES:
                table_upper = table.upper()
                # Check if table name appears as a word boundary
                if table_upper in query_words:
                    used_tables.append(table)
                # Also check for table with aliases (e.g., "companies c", "FROM companies AS c")
                if re.search(rf'\b{table_upper}\b(\s+AS\s+\w+|\s+\w+)?', query_upper):
                    used_tables.append(table)
            
            if not used_tables:
                logger.warning(f"No allowed tables detected in query: {query}")
                logger.info(f"Available tables: {ALLOWED_TABLES}")
                logger.info(f"Query words: {query_words}")
                return False, f"No allowed tables detected. Available tables: {', '.join(sorted(ALLOWED_TABLES))}"
            
            logger.info(f"Detected tables in query: {used_tables}")
            return True, "Query is valid"
            
        except Exception as e:
            logger.error(f"Validation error: {str(e)}")
            return False, f"Validation error: {str(e)}"

    def get_query_examples(self, question: str) -> List[Dict]:
        """Fixed: Removed @st.cache_data decorator"""
        examples = [

        ]
        return examples[:5]

# Utility Functions
def query_as_list(db: SQLDatabase, query: str) -> List[str]:
    """Fixed: Better error handling and fallback"""
    try:
        res = db.run(query)
        if isinstance(res, str):
            # Try to parse as literal
            try:
                parsed = ast.literal_eval(res)
                if isinstance(parsed, list):
                    res = [el for sub in parsed for el in sub if el]
                else:
                    res = [str(parsed)]
            except (ValueError, SyntaxError):
                # If parsing fails, split by common delimiters
                res = [item.strip() for item in res.split('\n') if item.strip()]
        
        # Clean up the results
        cleaned = []
        for item in res:
            if isinstance(item, (list, tuple)):
                cleaned.extend([str(x) for x in item if x])
            else:
                cleaned.append(str(item))
        
        # Remove numbers and clean strings
        cleaned = [re.sub(r"\b\d+\b", "", string).strip() for string in cleaned]
        cleaned = [item for item in cleaned if item and len(item) > 1]
        
        return list(set(cleaned))[:100]  # Limit to 100 items
    except Exception as e:
        logger.error(f"Error querying list: {e}")
        return ["Sample Company", "Sample Candidate"]  # Fallback

def extract_sql_query(content: str) -> Optional[str]:
    """Fixed: Better SQL extraction with more patterns"""
    if not content:
        return None
        
    patterns = [
        r'```sql\s*([\s\S]+?)```',
        r'```\s*(SELECT[\s\S]+?)```',
        r'(SELECT[\s\S]+?;)',
        r'Query:\s*```sql\s*([\s\S]+?)```',
        r'SQL Query:\s*```sql\s*([\s\S]+?)```',
        r'```\s*(SELECT[\s\S]+?)(?=```|\Z)',
        r'SQL:\s*(SELECT[\s\S]+?)(?=\n\n|\Z)',
    ]
    
    for pattern in patterns:
        match = re.search(pattern, content, re.IGNORECASE | re.MULTILINE | re.DOTALL)
        if match:
            query = match.group(1).strip()
            # Clean up the query
            query = re.sub(r'^sql\s*', '', query, flags=re.IGNORECASE)
            query = re.sub(r'\s*```\s*$', '', query)
            query = query.strip()
            
            # Ensure it's a SELECT query
            if query.upper().startswith('SELECT'):
                return query
    
    # Try to find SELECT statements directly in content
    select_match = re.search(r'(SELECT[\s\S]+?)(?=\n\n|$)', content, re.IGNORECASE)
    if select_match:
        query = select_match.group(1).strip()
        # Remove trailing punctuation that's not part of SQL
        query = re.sub(r'[.!?]+$', '', query)
        return query if query.upper().startswith('SELECT') else None
    
    return None

# Streamlit UI Components
def setup_page():
    st.set_page_config(
        page_title="HoppJobs Database Assistant",
        page_icon="",
        layout="wide",
        initial_sidebar_state="expanded"
    )
    
    # Custom CSS
    st.markdown("""
    <style>
    .main-header {
        background: linear-gradient(90deg, #667eea 0%, #764ba2 100%);
        padding: 1rem;
        border-radius: 10px;
        margin-bottom: 2rem;
    }
    .main-header h1 {
        color: white;
        margin: 0;
        text-align: center;
    }
    .main-header p {
        color: #f0f0f0;
        margin: 0.5rem 0 0 0;
        text-align: center;
    }
    .stAlert > div {
        border-radius: 10px;
    }
    .query-box {
        background: #f8f9fa;
        padding: 1rem;
        border-radius: 10px;
        border-left: 4px solid #667eea;
        margin: 1rem 0;
    }
    .slow-query {
        border-left: 4px solid #ff9800;
    }
    .dangerous-query {
        border-left: 4px solid #f44336;
    }
    </style>
    """, unsafe_allow_html=True)

def display_results_professionally(df: pd.DataFrame, query: str, question: str, execution_time: float):
    """Display results with performance metrics and export options"""
    col1, col2 = st.columns([2, 1])
    
    with col1:
        st.markdown("###  Query Results")
        
        if not df.empty:
            st.markdown(f"**Records Found:** {len(df)}")
            st.markdown(f"**Columns:** {len(df.columns)}")
            st.markdown(f"**Execution Time:** {execution_time:.2f}s")
            
            # Highlight slow queries
            query_box_class = "query-box slow-query" if execution_time > 2.0 else "query-box"
            st.markdown(f'<div class="{query_box_class}">', unsafe_allow_html=True)
            
            st.dataframe(
                df,
                use_container_width=True,
                hide_index=True,
                column_config={
                    col: st.column_config.TextColumn(
                        col.replace('_', ' ').title(),
                        help=f"Data from {col} column"
                    ) for col in df.columns
                }
            )
            st.markdown('</div>', unsafe_allow_html=True)
            
            # Show statistics for numeric columns
            numeric_cols = df.select_dtypes(include=['number']).columns
            if len(numeric_cols) > 0:
                with st.expander("📈 Summary Statistics"):
                    st.dataframe(df[numeric_cols].describe())

            # Export options
            st.markdown("### Export Options")
            col_exp1, col_exp2, col_exp3 = st.columns(3)
            
            with col_exp1:
                csv = df.to_csv(index=False)
                st.download_button(
                    label="📄 Download as CSV",
                    data=csv,
                    file_name="hoppjobs_query_results.csv",
                    mime="text/csv"
                )
            
            with col_exp2:
                json_data = df.to_json(orient='records', indent=2)
                st.download_button(
                    label="📋 Download as JSON",
                    data=json_data,
                    file_name="hoppjobs_query_results.json",
                    mime="application/json"
                )
            
            with col_exp3:
                excel_buffer = io.BytesIO()
                df.to_excel(excel_buffer, index=False, engine='openpyxl')
                excel_buffer.seek(0)
                st.download_button(
                    label=" Download as Excel",
                    data=excel_buffer,
                    file_name="hoppjobs_query_results.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                )
        else:
            st.info("🔍 No results found for your query.")
    
    with col2:
        st.markdown("### 🔍 Query Details")
        st.markdown("**Original Question:**")
        st.info(question)
        
        st.markdown("**Execution Status:**")
        if not df.empty:
            st.success(f"✅ Successfully retrieved {len(df)} records")
        else:
            st.warning("⚠️ Query executed but no data returned")

# AI Agent Initialization
def initialize_agent(db_manager: DatabaseManager):
    """Fixed: Better error handling and fallbacks"""
    try:
        llm = ChatOpenAI(
            model="gpt-4.1-mini",
            temperature=0.1,
            api_key=os.getenv('OPENAI_API_KEY'),
            max_retries=3,
            request_timeout=30
        )

        # Create SQL toolkit with our custom DB manager
        toolkit = SQLDatabaseToolkit(db=db_manager.get_sqlalchemy_db(), llm=llm)
        
        # Get tools excluding the default sql_db_query
        tools = [t for t in toolkit.get_tools() if t.name != "sql_db_query"]
        
        # Add vector search tool for proper nouns with better error handling
        try:
            # SOLUTION: Check network connectivity first
            import socket
            test_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            test_socket.settimeout(3)  # 3-second timeout
            
            try:
                # Try to connect to OpenAI's Azure storage
                test_socket.connect(("openaipublic.blob.core.windows.net", 443))
                logger.info("Network connectivity to Azure blob storage confirmed")
            except (socket.timeout, ConnectionRefusedError, OSError) as e:
                logger.warning(f"Network blocked for embeddings: {e}. Using fallback embeddings.")
                # SOLUTION: Use fake embeddings when network is blocked
                from langchain_community.embeddings import FakeEmbeddings
                embeddings = FakeEmbeddings(size=1536)  # Fallback option
            else:
                # SOLUTION: Configure TIKTOKEN_CACHE_DIR to avoid remote downloads
                os.environ["TIKTOKEN_CACHE_DIR"] = os.path.abspath(".tiktoken_cache")
                if not os.path.exists(".tiktoken_cache"):
                    os.makedirs(".tiktoken_cache")
                
                embeddings = OpenAIEmbeddings(
                    model="text-embedding-3-large",
                    api_key=os.getenv('OPENAI_API_KEY'),
                    request_timeout=60  # Increased timeout
                )
            finally:
                test_socket.close()
            
            # Get sample data with fallbacks
            try:
                company_names = query_as_list(
                    db_manager.get_sqlalchemy_db(), 
                    "SELECT name FROM companies LIMIT 100"
                )
            except Exception:
                company_names = ["Sample Company A", "Sample Company B"]
                
            try:
                candidate_names = query_as_list(
                    db_manager.get_sqlalchemy_db(), 
                    "SELECT name FROM candidates LIMIT 100"
                )
            except Exception:
                candidate_names = ["John Doe", "Jane Smith"]
            
            # Ensure we have some data for vector store
            all_names = company_names + candidate_names
            if not all_names:
                all_names = ["sample company", "sample candidate", "software engineer", "manager"]
            
            vector_store = FAISS.from_texts(all_names, embeddings)
            retriever = vector_store.as_retriever(search_kwargs={"k": 5})
            
            retriever_tool = create_retriever_tool(
                retriever,
                name="search_proper_nouns",
                description="Search for company or candidate names when you need to find specific entities"
            )
            tools.append(retriever_tool)
            logger.info("Vector search tool initialized successfully")
            
        except Exception as e:
            logger.warning(f"Vector store init failed, continuing without it: {e}")

        # System message with better database schema guidance
        system_message = f"""
You are an expert SQL assistant for the HoppJobs recruitment database. Your primary goal is to generate accurate, safe, and efficient SQL queries.

## CRITICAL SAFETY RULES
1. **ONLY SELECT queries** - Never generate INSERT, UPDATE, DELETE, DROP, CREATE, ALTER, or any data modification commands
2. **Always use LIMIT** - Include LIMIT clause to prevent large result sets (default: LIMIT 100)
3. **Validate table names** - Only use tables from the ALLOWED_TABLES list
4. **Handle NULLs properly** - Use COALESCE(), IFNULL(), or IS NOT NULL as appropriate
5. **Use explicit JOINs** - Always specify JOIN type (INNER, LEFT, RIGHT) with clear aliases

## AVAILABLE TABLES
{', '.join(sorted(ALLOWED_TABLES))}



## TEXT PROCESSING RULES

### Organization Name Extraction
When users mention organization names in their queries, extract the core organization name intelligently:

**Examples of text processing:**
- "HR global organization" → Extract "HR global"
- "InfiHire company details" → Extract "InfiHire"
- "Lets Transport jobs" → Extract "Lets Transport"
- "show me TCS candidates" → Extract "TCS"
- "Microsoft India pvt ltd" → Extract "Microsoft India"

**Processing Logic:**
1. Remove common suffixes: "organization", "company", "pvt ltd", "private limited", "ltd", "inc", "corp"
2. Remove common prefixes: "the", "a", "an"
3. Trim whitespace and use the cleaned name for database matching
4. Use LIKE '%extracted_name%' for flexible matching in queries

**Implementation in queries:**
```sql
-- Instead of exact match
WHERE o.name = 'HR global organization'

-- Use flexible matching
WHERE LOWER(o.name) LIKE LOWER('%HR global%')
-- OR for more precise matching
WHERE LOWER(TRIM(o.name)) LIKE LOWER('%HR global%')

## DATABASE SCHEMA & RELATIONSHIPS

### Core Entity Relationships
```
users (admins/recruiters) 
  ├── user_roles (team hierarchy)
  ├── organizations (created_by)
  ├── companies (created_by)
  └── tasks (assigned_poc, created_by)

organizations
  ├── companies (organization_id)
  └── contacts (organization_id)

companies
  └── jobs (company_id)

jobs
  ├── job_evaluations (job_id)
  ├── candidate_leads (job_id)
  ├── job_candidates (job_id)
  └── tasks (job_id)

contacts
  └── candidates (contact_id)

candidates
  ├── candidate_leads (candidate_id)
  └── job_candidates (candidate_id)

job_candidates
  └── candidate_evaluations (job_candidate_id)
```

### Table Details

#### 1. users (System Users)
- **Primary Key**: user_id
- **Key Fields**: name, email, phone, active_flag
- **Roles**: Links to user_roles for role_id (1=admin, 2=recruiter)
- **Sample**: name='Harshit Gupta', email='harshit@infihire.com'

#### 2. user_roles (Team Hierarchy)
- **Primary Key**: user_role_id
- **Foreign Keys**: user_id → users, manager_id → users, supplier_id → suppliers, company_id → companies
- **Key Fields**: role_id (1=admin, 2=recruiter), active_flag
- **Purpose**: Defines reporting structure and team relationships

#### 3. organizations (Client/Supplier Entities)
- **Primary Key**: organization_id
- **Foreign Keys**: created_by → users, supplier_id → suppliers, company_id → companies
- **Key Fields**: name, type (SUPPLIER/COMPANY), active_flag
- **Sample**: name='InfiHire', type='SUPPLIER'
- **Name Matching**: Use LIKE '%extracted_name%' for flexible organization name matching

#### 4. companies (Job Posting Clients)
- **Primary Key**: company_id
- **Foreign Keys**: organization_id → organizations, created_by → users
- **Key Fields**: name, active_flag, intro, establishment_year
- **Sample**: name='Lets Transport'
- **Name Matching**: Use LIKE '%extracted_name%' for flexible company name matching

#### 5. jobs (Job Postings)
- **Primary Key**: job_id
- **Foreign Keys**: company_id → companies, created_by → users, currency → currencies
- **Key Fields**: designation, ctc_fixed_min, ctc_fixed_max, pay_type, role_type, benefits_text, responsibilities
- **Sample**: designation='City Head - Operations', ctc_fixed_min=20.00

#### 6. contacts (Candidate Contact Information)
- **Primary Key**: contact_id
- **Foreign Keys**: organization_id → organizations, created_by → users
- **Key Fields**: name, email, phone, active_flag
- **Sample**: name='Anantharaman Mani', email='anantharaman.m@hcl.com'
- **Name Matching**: Use LIKE '%extracted_name%' for flexible contact name matching

#### 7. candidates (Candidate Profiles)
- **Primary Key**: candidate_id
- **Foreign Keys**: contact_id → contacts, created_by → users
- **Key Fields**: gender, age, present_ctc, expected_ctc, comment (skills), total_experience, active_flag
- **Sample**: total_experience=7.50, comment='Strong leadership skills'

#### 8. candidate_leads (Sourced Candidates)
- **Primary Key**: candidate_lead_id
- **Foreign Keys**: job_id → jobs, candidate_id → candidates, contact_id → contacts, assigned_user_id → users
- **Key Fields**: status (OPEN, CLOSED, OPPORTUNITY, SENT), campaign_name, score, active_flag
- **Business Rule**: status='SENT' converts to job_candidates

#### 9. job_candidates (Job Applications)
- **Primary Key**: job_candidate_id
- **Foreign Keys**: job_id → jobs, candidate_id → candidates, screened_by → users
- **Key Fields**: status, ctc, designation, screening_log, screening_timestamp, active_flag
- **Status Values**: SCREENING, SCREENING_REJECTED, EVALUATING, EVALUATION_REJECTED, OFFERED, JOINED, OFFER_REJECTED, DROPPED_AFTER_JOINING, TERMINATED, DUPLICATE

#### 10. job_evaluations (Evaluation Rounds)
- **Primary Key**: job_evaluation_id
- **Foreign Keys**: job_id → jobs, created_by → users
- **Key Fields**: name, order, type, active_flag
- **Business Rule**: •  order=1: This is always the screening round.
                    • order≥2: These represent subsequent evaluation rounds (e.g., round-1 is order=2, round-2 is order=3, and so on).
                    •   User inputs like ‘round-1’ , ‘round-2`,‘round-3`,‘round-4`,‘round-5` should be interpreted as order=2 , order=3,order=4,order=5,order=6 respectively, following the established mapping.

#### 11. candidate_evaluations (Round Results)
- **Primary Key**: candidate_evaluation_id
- **Foreign Keys**: candidate_id → candidates, job_candidate_id → job_candidates, job_evaluation_id → job_evaluations
- **Key Fields**: status (ACCEPTED, REJECTED, PENDING, DROPPED), feedback, active_flag
- **Business Rule**: Only for job_candidates with status='EVALUATING'

#### 12. tasks (Work Assignments)
- **Primary Key**: task_id
- **Foreign Keys**: job_id → jobs, assigned_poc → users, created_by → users, supplier_id → suppliers
- **Key Fields**: task_category, assigned_target, achieved_target, assigned_date, submission_date, active_flag
- **Categories**: 
  - SPOC_TARGET (sourcing candidates)
  - SPOC_CANDIDATE_OFFERED_TARGET (getting offers)
  - JD_TARGET, SUPPLIER_TARGET, SALES_POC_TARGET, REVENUE_TARGET

## CRITICAL BUSINESS RULES

### Status Mapping for job_candidates
```sql
CASE
    WHEN jc.status = 'SCREENING' THEN 'Pending for internal screening'
    WHEN jc.status = 'SCREENING_REJECTED' THEN 'Rejected in internal screening'
    WHEN jc.status = 'EVALUATING' THEN 'In process by client'
    WHEN jc.status = 'EVALUATION_REJECTED' THEN 'Rejected by client'
    WHEN jc.status = 'OFFERED' AND jc.ctc > 0 THEN 'Offered'
    WHEN jc.status = 'OFFERED' THEN 'Offer Pending'
    WHEN jc.status = 'JOINED' THEN 'Joined'
    WHEN jc.status = 'OFFER_REJECTED' THEN 'Offer rejected'
    WHEN jc.status = 'DROPPED_AFTER_JOINING' THEN 'Dropped after joining'
    WHEN jc.status = 'TERMINATED' THEN 'Terminated by client'
    WHEN jc.status = 'DUPLICATE' THEN 'Duplicate'
    ELSE 'Unknown Status'
END AS application_status
```

### Team Hierarchy Template
```sql
WITH RECURSIVE team_hierarchy AS (
    -- Base case: Get the specified admin/team lead and their direct reports
    SELECT 
        ur.user_id,
        ur.manager_id,
        ur.user_id AS team_lead_id,
        ur.supplier_id,
        ur.role_id,
        u.name AS user_name,
        COALESCE(u2.name, 'None') AS manager_name,
        0 AS hierarchy_level
    FROM user_roles ur
    INNER JOIN users u ON ur.user_id = u.user_id AND u.active_flag = 1
    LEFT JOIN users u2 ON ur.manager_id = u2.user_id AND u2.active_flag = 1
    WHERE ur.active_flag = 1
        AND ur.role_id IN (1, 2)
        AND (ur.manager_id = (SELECT user_id FROM users WHERE name = ? AND active_flag = 1)
             OR ur.user_id = (SELECT user_id FROM users WHERE name = ? AND active_flag = 1))
    
    UNION ALL
    
    -- Recursive case: Get subordinates
    SELECT 
        ur2.user_id,
        ur2.manager_id,
        t.team_lead_id,
        ur2.supplier_id,
        ur2.role_id,
        u.name AS user_name,
        COALESCE(u2.name, 'None') AS manager_name,
        t.hierarchy_level + 1
    FROM user_roles ur2
    INNER JOIN team_hierarchy t ON ur2.manager_id = t.user_id
    INNER JOIN users u ON ur2.user_id = u.user_id AND u.active_flag = 1
    LEFT JOIN users u2 ON ur2.manager_id = u2.user_id AND u2.active_flag = 1
    WHERE ur2.role_id = 2
        AND ur2.supplier_id = t.supplier_id
        AND ur2.active_flag = 1
        AND t.hierarchy_level < 5
)
SELECT 
    user_name,
    CASE WHEN role_id = 1 THEN 'Admin' WHEN role_id = 2 THEN 'Recruiter' END AS role,
    manager_name,
    (SELECT name FROM users WHERE user_id = team_lead_id AND active_flag = 1) AS team_lead_name,
    hierarchy_level
FROM team_hierarchy
WHERE team_lead_id = (SELECT user_id FROM users WHERE name = ? AND active_flag = 1)
ORDER BY hierarchy_level, user_name
LIMIT 100;
```

## QUERY CONSTRUCTION GUIDELINES

### 1. Standard Query Structure
```sql
SELECT 
    -- Always exclude ID columns unless specifically requested
    -- Use meaningful aliases
    -- Include contact names, job designations, company names where relevant
FROM table_alias ta
INNER/LEFT JOIN other_table ot ON ta.foreign_key = ot.primary_key
WHERE 
    -- Always filter by active_flag = 1 unless historical data needed
    -- Include specific business logic filters
ORDER BY relevant_column
LIMIT 100; -- Always include limit
```

### 2. Required Filters
- **Active Records**: `active_flag = 1` for all tables unless historical data is needed
- **Valid Users**: `users.active_flag = 1` in all user-related joins
- **Current Date Context**: Use `CURDATE()` or `'{datetime.now().strftime('%Y-%m-%d')}'` for time-based queries

### 3. Common Join Patterns
```sql
-- Get candidate details with contact info
FROM job_candidates jc
INNER JOIN candidates c ON jc.candidate_id = c.candidate_id
INNER JOIN contacts ct ON c.contact_id = ct.contact_id

-- Get job details with company info
FROM jobs j
INNER JOIN companies co ON j.company_id = co.company_id
LEFT JOIN organizations o ON co.organization_id = o.organization_id

-- Get user details with roles
FROM users u
INNER JOIN user_roles ur ON u.user_id = ur.user_id
LEFT JOIN users mgr ON ur.manager_id = mgr.user_id

-- Get evaluation details for EVALUATING candidates
FROM job_candidates jc
INNER JOIN candidate_evaluations ce ON jc.job_candidate_id = ce.job_candidate_id
INNER JOIN job_evaluations je ON ce.job_evaluation_id = je.job_evaluation_id
WHERE jc.status = 'EVALUATING'
```

## COMMON QUERY SCENARIOS

### 1. Candidate Progress Tracking
```sql
-- Template for tracking candidates in evaluation
SELECT 
    ct.name AS candidate_name,
    j.designation AS job_title,
    co.name AS company_name,
    je.name AS current_round,
    ce.status AS round_status,
    ce.feedback
FROM job_candidates jc
INNER JOIN candidates c ON jc.candidate_id = c.candidate_id
INNER JOIN contacts ct ON c.contact_id = ct.contact_id
INNER JOIN jobs j ON jc.job_id = j.job_id
INNER JOIN companies co ON j.company_id = co.company_id
INNER JOIN candidate_evaluations ce ON jc.job_candidate_id = ce.job_candidate_id
INNER JOIN job_evaluations je ON ce.job_evaluation_id = je.job_evaluation_id
WHERE jc.status = 'EVALUATING'
    AND jc.active_flag = 1
    AND c.active_flag = 1
    AND ct.active_flag = 1
ORDER BY j.designation, ct.name
LIMIT 100;
```

### 2. Task Performance Analysis
```sql
-- Template for task completion tracking
SELECT 
    u.name AS assigned_to,
    t.task_category,
    t.assigned_target,
    t.achieved_target,
    CASE 
        WHEN t.achieved_target >= t.assigned_target THEN 'Completed'
        ELSE 'In Progress'
    END AS completion_status,
    j.designation AS job_title,
    co.name AS company_name
FROM tasks t
INNER JOIN users u ON t.assigned_poc = u.user_id
LEFT JOIN jobs j ON t.job_id = j.job_id
LEFT JOIN companies co ON j.company_id = co.company_id
WHERE t.active_flag = 1
    AND u.active_flag = 1
ORDER BY u.name, t.task_category
LIMIT 100;
```

### 3. Team Performance Metrics
```sql
-- Template using team hierarchy
WITH RECURSIVE team_hierarchy AS (
    -- [Use the team hierarchy template above]
)
SELECT 
    th.user_name AS team_member,
    th.role,
    COUNT(DISTINCT cl.candidate_lead_id) AS leads_sourced,
    COUNT(DISTINCT jc.job_candidate_id) AS applications_screened,
    COUNT(DISTINCT CASE WHEN jc.status = 'OFFERED' THEN jc.job_candidate_id END) AS offers_made
FROM team_hierarchy th
LEFT JOIN candidate_leads cl ON th.user_id = cl.assigned_user_id AND cl.active_flag = 1
LEFT JOIN job_candidates jc ON th.user_id = jc.screened_by AND jc.active_flag = 1
WHERE th.team_lead_id = (SELECT user_id FROM users WHERE name = ? AND active_flag = 1)
GROUP BY th.user_id, th.user_name, th.role
ORDER BY th.hierarchy_level, th.user_name
LIMIT 100;
```

## ERROR PREVENTION CHECKLIST

### Before generating any query, verify:
1. ✅ All table names are in ALLOWED_TABLES
2. ✅ Query starts with SELECT (no modifications)
3. ✅ All JOINs are explicit with proper aliases
4. ✅ active_flag = 1 filters are included
5. ✅ LIMIT clause is present
6. ✅ No ID columns in SELECT unless requested
7. ✅ NULL handling for optional fields
8. ✅ Proper CASE statements for status mapping
9. ✅ Date functions use correct MySQL syntax
10. ✅ **Name matching uses LIKE '%extracted_name%' with LOWER() for case-insensitive search**
11. ✅ **Organization/company/user names are properly extracted from user input**

### Common Mistakes to Avoid:
- ❌ Using table names not in ALLOWED_TABLES
- ❌ Missing active_flag filters
- ❌ Implicit JOINs (use explicit INNER/LEFT JOIN)
- ❌ No LIMIT clause
- ❌ Selecting ID columns unnecessarily
- ❌ Not handling NULL values in optional fields
- ❌ Incorrect date format or functions
- ❌ Missing table aliases in complex queries
- ❌ **Using exact name matching instead of flexible LIKE matching**
- ❌ **Not extracting core names from user input (e.g., using "HR global organization" instead of "HR global")**

## RESPONSE FORMAT

For every query request, provide:
1. **Extracted Names** (if applicable):
Show what names were extracted from the user input for matching.

2. **SQL Query** (in code block):
```sql
-- Your optimized query here
```

3. **Query Explanation** (2-3 sentences):
Brief explanation of what the query does, key business logic, and main joins used.

4. **Expected Output Columns**:
List the columns that will be returned and their meaning.

5. **Business Insights** (if applicable):
Any relevant business context or insights the results might reveal.

## CURRENT CONTEXT
- **Current Date**: {datetime.now().strftime('%Y-%m-%d')}
- **Database Type**: MySQL
- **Character Set**: UTF-8
- **Time Zone**: Consider Indian Standard Time for date operations
-

Remember: Your goal is to provide accurate, safe, and efficient SQL queries that help users understand their recruitment data while maintaining data integrity and security.
"""

        memory = MemorySaver()
        agent_executor = create_react_agent(llm, tools, checkpointer=memory)

        return {
            "agent": agent_executor,
            "system_message": system_message,
            "llm": llm
        }
        
    except Exception as e:
        logger.error(f"Agent initialization failed: {e}")
        raise

# Main Application
def main():
    setup_page()
    
    # Header
    st.markdown("""
    <div class="main-header">
        <h1> HoppJobs Database Assisstant</h1>
       
    </div>
    """, unsafe_allow_html=True)

    # Initialize system
    if 'db_manager' not in st.session_state:
        with st.spinner("🔄 Initializing database connections..."):
            try:
                st.session_state.db_manager = DatabaseManager()
                st.session_state.agent = initialize_agent(st.session_state.db_manager)
                st.session_state.query_history = []
                logger.info("System initialized successfully")
            except Exception as e:
                st.error(f"Initialization failed: {str(e)}")
                logger.error(f"System initialization error: {str(e)}")
                st.stop()

    # Sidebar
    with st.sidebar:
        st.markdown("### System Status")
        st.success(" Database Connected")
        st.success(f" Connection Pool: {st.session_state.db_manager.db_config['pool_size']} connections")
        
        st.markdown("### Available Tables")
        for table in sorted(ALLOWED_TABLES):
            st.markdown(f"• {table}")
        
       

    # Main interface
    st.markdown("### 💬 Ask Your Question")
    
    # Use example if selected
    question = st.text_area(
        "Enter your question about the recruitment data:",
        value=st.session_state.get('example_question', ''),
        height=100,
        placeholder="e.g., Show active candidates for software engineer roles, List all jobs at tech companies, Count candidates by status",
        key="question_input"
    )
    
    # Clear example after use
    if 'example_question' in st.session_state:
        del st.session_state.example_question

    # Add debug mode
    debug_mode = st.checkbox("🐛 Debug Mode", help="Show detailed logs and intermediate steps")

    if st.button(" Generate & Execute Query", type="primary", use_container_width=True):
        if question.strip():
            start_time = time.time()
            
            with st.spinner("🔍 Processing your query..."):
                try:
                    # Execute with agent
                    config = {"configurable": {"thread_id": f"user_{int(time.time())}"}}
                    enhanced_prompt = f"""
                    {st.session_state.agent['system_message']}
                    
                    User Question: {question}
                    
                    Generate a SQL query that answers this question precisely.
                    Remember to:
                    - Use only the allowed tables
                    - Include appropriate JOINs if multiple tables are needed
                    - Add reasonable LIMIT clause (e.g., LIMIT 1000 for large datasets)
                    - Use clear column aliases for better readability
                    """
                    
                    if debug_mode:
                        st.markdown("### 🔍 Debug Information")
                        st.write("Enhanced prompt sent to AI:")
                        with st.expander("Show Prompt"):
                            st.text(enhanced_prompt)
                    
                    response = st.session_state.agent['agent'].invoke(
                        {"messages": [("user", enhanced_prompt)]},
                        config=config
                    )
                    
                    if debug_mode:
                        st.write("Raw AI Response:")
                        with st.expander("Show Response"):
                            st.json(str(response))
                    
                    # Extract SQL from response
                    sql_query = None
                    explanation = ""
                    
                    if "messages" in response:
                        for message in response["messages"]:
                            content = str(getattr(message, 'content', message))
                            if debug_mode:
                                st.write(f"Processing message content: {content[:200]}...")
                            
                            extracted_sql = extract_sql_query(content)
                            if extracted_sql:
                                sql_query = extracted_sql
                                if debug_mode:
                                    st.success(f"✅ Extracted SQL: {sql_query[:100]}...")
                            elif len(content) > 50 and not sql_query:  # Get explanation
                                explanation = content
                    
                    if sql_query:
                        # Display generated query
                        st.markdown("### SQL Query")
                        st.code(sql_query, language="sql")
                        
                        # Validate before execution
                        is_valid, validation_msg = st.session_state.db_manager.validate_query(sql_query)
                        
                        if debug_mode:
                            st.write(f"Query validation: {is_valid} - {validation_msg}")
                        
                        if is_valid:
                            # Execute with metrics
                            exec_start = time.time()
                            success, rows, message = st.session_state.db_manager.execute_query(sql_query)
                            exec_time = time.time() - exec_start
                            
                            if success:
                                df = pd.DataFrame(rows)
                                
                                # Track in history
                                query_hash = hashlib.md5(sql_query.encode()).hexdigest()
                                st.session_state.query_history.append({
                                    "timestamp": datetime.now().isoformat(),
                                    "question": question,
                                    "query_hash": query_hash,
                                    "execution_time": exec_time,
                                    "result_count": len(df)
                                })
                                
                                # Display results
                                display_results_professionally(df, sql_query, question, exec_time)
                                
                                if explanation:
                                    with st.expander("🔍 AI Explanation"):
                                        st.write(explanation)
                            else:
                                st.error(f"❌ Execution failed: {message}")
                        else:
                            st.error(f"❌ Query validation failed: {validation_msg}")
                            st.info("💡 Try rephrasing your question or use simpler terms")
                    else:
                        st.warning("⚠️ No valid SQL query could be generated from the AI response")
                        st.info("💡 Try rephrasing your question more specifically")
                        
                        if debug_mode:
                            st.write("AI response did not contain extractable SQL")
                        
                except Exception as e:
                    logger.error(f"Query processing error: {str(e)}")
                    st.error(f"❌ Error processing query: {str(e)}")
                    
                    if debug_mode:
                        st.exception(e)
                    
            total_time = time.time() - start_time
            logger.info(f"Total processing time: {total_time:.2f}s")
        else:
            st.warning("⚠️ Please enter a question")

    # Show query history
    if st.session_state.query_history:
        with st.expander(" Query History (Last 10)"):
            history_df = pd.DataFrame(st.session_state.query_history[-10:])
            history_df['timestamp'] = pd.to_datetime(history_df['timestamp']).dt.strftime('%H:%M:%S')
            st.dataframe(
                history_df[['timestamp', 'question', 'result_count', 'execution_time']],
                column_config={
                    "timestamp": "Time",
                    "question": "Question", 
                    "result_count": "Results",
                    "execution_time": st.column_config.NumberColumn(
                        "Time (s)",
                        format="%.2f"
                    )
                },
                hide_index=True,
                use_container_width=True
            )

    # Footer
    st.markdown("---")
    st.markdown(
        "<div style='text-align: center; color: #666;'>"
        "</div>", 
        unsafe_allow_html=True
    )

if __name__ == "__main__":
    main()


