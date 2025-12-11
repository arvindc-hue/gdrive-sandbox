#!/usr/bin/env python3
"""
Local Google Drive MCP Simulator

This simulator creates a task-specific database clone and executes
Google Drive tool calls locally with proper permission enforcement.

Key Features:
- Clones seed database per task
- Respects user permissions from database
- Validates auth tokens
- Executes tool calls as database operations
- Compatible with task verifiers
"""

import sqlite3
import json
import os
import shutil
from datetime import datetime
from typing import Dict, List, Any, Optional
import hashlib


class GDriveLocalSimulator:
    """Local simulator for Google Drive MCP tools"""

    def __init__(self, task_id: str, template_db_path: str = None):
        """
        Initialize the simulator for a specific task

        Args:
            task_id: Unique task identifier
            template_db_path: Path to template database file
        """
        self.task_id = task_id
        self.script_dir = os.path.dirname(os.path.abspath(__file__))

        # Default template DB path
        if template_db_path is None:
            template_db_path = os.path.join(self.script_dir, "gdrive_v5_template.db")

        self.template_db_path = template_db_path
        # Use taskdb_xxx.db naming for isolated task databases
        self.db_path = os.path.join(self.script_dir, f"taskdb_{task_id}.db")
        self.conn = None
        self.current_user = None

    def clone_database(self) -> bool:
        """Create the task-specific database from schema + seed data.

        IMPORTANT: Every task gets its own isolated database (taskdb_xxx.db)
        built fresh from schema JSON and seed SQL. This ensures:
        - No cross-task contamination
        - No modification of template database
        - Clean starting state for each task execution

        This method builds `taskdb_<ID>.db` from sources before any tool calls run.

        Returns:
            bool: True if successful
        """
        print(f"🔧 Creating local database for task {self.task_id}...")

        try:
            self._build_db_from_sources()

            # Open the freshly built database
            self.conn = sqlite3.connect(self.db_path)
            self.conn.row_factory = sqlite3.Row

            print(f"✅ Database ready at: {self.db_path}")
            return True

        except Exception as e:
            print(f"❌ Failed to build database: {e}")
            return False

    def _build_db_from_sources(self):
        """Materialize a new SQLite DB from schema JSON + seed SQL."""
        schema_path = os.environ.get(
            "GDRIVE_V5_SCHEMA_PATH",
            "/Users/path/gdrive-v5-schema.json",
        )

        # Prefer the FIXED version with corrected permission roles (organizer→writer for files)
        seed_candidates = [
            "/Users/path/new_drive_v5.sql"
        ]
        seed_path = next((p for p in seed_candidates if os.path.exists(p)), None)

        if not os.path.exists(schema_path):
            raise FileNotFoundError(f"Schema JSON not found at {schema_path}")
        if seed_path is None:
            raise FileNotFoundError("Seed SQL not found in Downloads")

        # Clean up any existing DB for this task
        if os.path.exists(self.db_path):
            os.remove(self.db_path)

        # Build schema from JSON
        with open(schema_path, "r") as f:
            schema = json.load(f)

        tables = schema.get("complete_schema", {}).get("tables", {})

        # Default table order respects FK dependencies
        table_order = [
            'users', 'groups', 'drives', 'blobs', 'labels', 'id_pool',
            'apps', 'files', 'permissions', 'file_owners', 'file_labels',
            'comments', 'replies', 'revisions', 'thumbnails', 'path_closure',
            'permission_details', 'group_memberships', 'drive_memberships',
            'channels', 'drive_channels', 'subscriptions', 'webhook_deliveries',
            'changes', 'change_tokens', 'operations', 'access_proposals',
            'share_links', 'trash_log', 'uploads'
        ]

        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()

        # Disable FK checks while creating + seeding
        cur.executescript("PRAGMA foreign_keys = OFF;")

        for table in table_order:
            if table not in tables:
                continue
            sql = self._generate_create_table_sql(table, tables[table])
            cur.executescript(sql)

        # Load seed data
        with open(seed_path, "r") as f:
            seed_sql = f.read()
        cur.executescript(seed_sql)

        # Ensure FK enforcement is re-enabled
        cur.executescript("PRAGMA foreign_keys = ON;")

        conn.commit()
        conn.close()

    @staticmethod
    def _generate_create_table_sql(table_name: str, table_info: Dict[str, Any]) -> str:
        """Generate CREATE TABLE + indexes from schema JSON."""
        columns = table_info.get('columns', {})
        foreign_keys = table_info.get('foreign_keys', [])
        indexes = table_info.get('indexes', [])

        def map_type(json_type: str) -> str:
            return json_type

        col_defs = []
        pk_columns = []

        for col_name, col_info in columns.items():
            parts = [f'"{col_name}"', map_type(col_info['type'])]

            # Collect primary-key columns; many tables use composite PK encoded
            # as integer rank (1,2,...) in `primary_key`
            if col_info.get('primary_key'):
                pk_columns.append(col_name)
            elif not col_info.get('nullable', True):
                parts.append('NOT NULL')

            col_defs.append(' '.join(parts))

        # Add composite PK constraint if needed
        if len(pk_columns) == 1:
            # Upgrade the single PK column definition to include PRIMARY KEY
            col_name = pk_columns[0]
            for i, definition in enumerate(col_defs):
                if definition.startswith(f'"{col_name}" '):
                    col_defs[i] = definition + ' PRIMARY KEY'
                    break
        elif len(pk_columns) > 1:
            col_defs.append(
                'PRIMARY KEY (' + ', '.join(f'"{c}"' for c in pk_columns) + ')'
            )

        fk_defs = []
        for fk in foreign_keys:
            constrained = ', '.join(f'"{c}"' for c in fk['constrained_columns'])
            referred = ', '.join(f'"{c}"' for c in fk['referred_columns'])
            fk_defs.append(
                f'FOREIGN KEY ({constrained}) REFERENCES "{fk["referred_table"]}" ({referred})'
            )

        all_defs = col_defs + fk_defs
        sql = f'CREATE TABLE "{table_name}" (\n  ' + ',\n  '.join(all_defs) + '\n);\n'

        index_sqls = []
        for idx in indexes:
            idx_name = idx['name']
            idx_cols = ', '.join(f'"{c}"' for c in idx['columns'])
            prefix = 'CREATE UNIQUE INDEX' if idx.get('unique') else 'CREATE INDEX'
            index_sqls.append(f'{prefix} "{idx_name}" ON "{table_name}" ({idx_cols});')

        if index_sqls:
            sql += '\n' + '\n'.join(index_sqls) + '\n'

        return sql

    def set_auth_token(self, token: str) -> bool:
        """
        Set the current user based on auth token

        Args:
            token: User authentication token

        Returns:
            bool: True if token is valid
        """
        if not self.conn:
            return False

        cursor = self.conn.cursor()
        cursor.execute(
            "SELECT * FROM users WHERE auth_token = ?",
            (token,)
        )

        user = cursor.fetchone()
        if user:
            self.current_user = dict(user)
            print(f"🔐 Authenticated as: {self.current_user['email']}")
            return True
        else:
            print(f"❌ Invalid auth token")
            return False

    def check_permission(self, file_id: str, required_role: str = "reader") -> bool:
        """
        Check if current user has required permission on file/drive

        Args:
            file_id: File or drive ID
            required_role: Minimum required role (reader, commenter, writer, owner)

        Returns:
            bool: True if user has permission
        """
        if not self.current_user:
            return False

        cursor = self.conn.cursor()
        roles = ["reader", "commenter", "writer", "fileOrganizer", "organizer", "owner"]
        required_role_level = roles.index(required_role) if required_role in roles else 0

        # 1) Explicit permission on file or drive (ignore deleted rows)
        cursor.execute(
            """
            SELECT role FROM permissions
            WHERE (file_id = ? OR drive_id = ?)
              AND (user_id = ? OR email_address = ?)
              AND (deleted = 0 OR deleted IS NULL)
            """,
            (file_id, file_id, self.current_user['id'], self.current_user['email']),
        )
        perm = cursor.fetchone()
        if perm and perm['role'] in roles:
            return roles.index(perm['role']) >= required_role_level

        # 2) Resolve drive_id for file IDs
        cursor.execute("SELECT drive_id FROM files WHERE id = ?", (file_id,))
        file_row = cursor.fetchone()
        drive_id = file_row['drive_id'] if file_row else file_id

        # 3) Drive-level permission rows
        cursor.execute(
            """
            SELECT role FROM permissions
            WHERE drive_id = ? AND (user_id = ? OR email_address = ?)
              AND (deleted = 0 OR deleted IS NULL)
            """,
            (drive_id, self.current_user['id'], self.current_user['email']),
        )
        perm = cursor.fetchone()
        if perm and perm['role'] in roles:
            return roles.index(perm['role']) >= required_role_level

        # 4) Drive memberships (shared drives)
        cursor.execute(
            """
            SELECT role FROM drive_memberships
            WHERE drive_id = ? AND user_id = ?
            """,
            (drive_id, self.current_user['id']),
        )
        perm = cursor.fetchone()
        if perm and perm['role'] in roles:
            return roles.index(perm['role']) >= required_role_level

        return False

    def check_drive_restrictions(self, drive_id: str) -> Optional[str]:
        """
        Check if current user meets drive-level restrictions

        Args:
            drive_id: Drive ID to check restrictions for

        Returns:
            str: Error message if restriction violated, None if all checks pass
        """
        if not self.current_user:
            return "User not authenticated"

        cursor = self.conn.cursor()

        # Get drive restrictions
        cursor.execute("""
            SELECT
                copy_requires_writer_permission,
                domain_users_only,
                drive_members_only,
                restricted_to_domain,
                org_unit_id
            FROM drives
            WHERE id = ?
        """, (drive_id,))

        drive = cursor.fetchone()
        if not drive:
            return f"Drive {drive_id} not found"

        # Check copy_requires_writer_permission
        if drive['copy_requires_writer_permission']:
            writer_roles = ["writer", "fileOrganizer", "organizer", "owner"]

            cursor.execute(
                """
                SELECT role FROM permissions
                WHERE drive_id = ? AND user_id = ? AND (deleted = 0 OR deleted IS NULL)
                """,
                (drive_id, self.current_user['id']),
            )
            perm = cursor.fetchone()

            if not perm:
                cursor.execute(
                    """
                    SELECT role FROM drive_memberships
                    WHERE drive_id = ? AND user_id = ?
                    """,
                    (drive_id, self.current_user['id']),
                )
                perm = cursor.fetchone()

            if not perm or perm['role'] not in writer_roles:
                # Fallback: writer permission on any file within the drive counts
                cursor.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM permissions p
                    JOIN files f ON f.id = p.file_id
                    WHERE f.drive_id = ?
                      AND p.user_id = ?
                      AND p.role IN ('writer','fileOrganizer','organizer','owner')
                      AND (p.deleted = 0 OR p.deleted IS NULL)
                    """,
                    (drive_id, self.current_user['id']),
                )
                alt = cursor.fetchone()
                if not alt or alt["cnt"] == 0:
                    return "Drive permission restrictions violated: copy_requires_writer_permission: User must have writer permission or higher"

        # Check domain_users_only
        if drive['domain_users_only']:
            # Extract user domain from email
            user_email = self.current_user.get('email', '')
            if '@' in user_email:
                user_domain = user_email.split('@')[1]

                # Get expected domain from drive's org_unit_id or restricted_to_domain
                # For now, we'll use a simple check: user must have a permission on the drive
                cursor.execute("""
                    SELECT COUNT(*) as has_perm FROM permissions
                    WHERE drive_id = ? AND user_id = ?
                """, (drive_id, self.current_user['id']))

                result = cursor.fetchone()
                if result['has_perm'] == 0:
                    cursor.execute(
                        """
                        SELECT COUNT(*) AS has_perm
                        FROM permissions p
                        JOIN files f ON f.id = p.file_id
                        WHERE f.drive_id = ? AND p.user_id = ?
                    """,
                        (drive_id, self.current_user['id']),
                    )
                    alt = cursor.fetchone()
                    if not alt or alt["has_perm"] == 0:
                        return "Drive permission restrictions violated: domain_users_only: User domain does not match drive domain"

        # Check drive_members_only
        if drive['drive_members_only']:
            # User must have explicit drive membership
            cursor.execute(
                """
                SELECT COUNT(*) as is_member FROM permissions
                WHERE drive_id = ? AND user_id = ? AND (deleted = 0 OR deleted IS NULL)
                """,
                (drive_id, self.current_user['id']),
            )

            result = cursor.fetchone()
            if result['is_member'] == 0:
                # Drive membership table also grants membership
                cursor.execute(
                    """
                    SELECT COUNT(*) as is_member
                    FROM drive_memberships
                    WHERE drive_id = ? AND user_id = ?
                    """,
                    (drive_id, self.current_user['id']),
                )
                result = cursor.fetchone()

            if result['is_member'] == 0:
                # Fallback: any permission on files within the drive counts as membership
                cursor.execute(
                    """
                    SELECT COUNT(*) AS is_member
                    FROM permissions p
                    JOIN files f ON f.id = p.file_id
                    WHERE f.drive_id = ? AND p.user_id = ? AND (p.deleted = 0 OR p.deleted IS NULL)
                """,
                    (drive_id, self.current_user['id']),
                )
                member = cursor.fetchone()
                if not member or member["is_member"] == 0:
                    return "Drive permission restrictions violated: drive_members_only: User must be a drive member"

        return None  # All checks passed

    def execute_tool(self, tool_name: str, parameters: Dict[str, Any]) -> Dict[str, Any]:
        """
        Execute a Google Drive tool call locally

        Args:
            tool_name: Name of the tool to execute
            parameters: Tool parameters

        Returns:
            dict: Tool execution result
        """
        if not self.conn:
            return {"error": "Database not initialized"}

        if not self.current_user:
            return {"error": "Not authenticated"}

        # Map tool names to handler methods
        tool_handlers = {
            "list_drives": self._list_drives,
            "get_drive": self._get_drive,
            "create_drive": self._create_drive,
            "update_drives": self._update_drives,
            "delete_drive": self._delete_drive,
            "list_files": self._list_files,
            "get_file": self._get_file,
            "get_files": self._get_file,  # Alias
            "create_file": self._create_file,
            "update_files": self._update_files,
            "delete_files": self._delete_files,
            "copy_files": self._copy_files,
            "list_permission": self._list_permission,
            "get_permission": self._get_permission,  # Add get_permission
            "create_permission": self._create_permission,
            "update_permission": self._update_permission,
            "delete_permission": self._delete_permission,
            "list_comments": self._list_comments,
            "get_comments": self._get_comments,
            "create_comments": self._create_comments,
            "update_comments": self._update_comments,
            "delete_comments": self._delete_comments,
            "export_files": self._export_files,
            "download_files": self._download_files,
            "get_changes_start_page_token": self._get_changes_start_page_token,
            "list_changes": self._list_changes,
            "list_files_labels": self._list_files_labels,
            "modify_files_labels": self._modify_files_labels,
            "get_app": self._get_app,
            "list_apps": self._list_apps,
            "get_about": self._get_about,
            "watch_files": self._watch_files,
            "stop_channels": self._stop_channels,
            "hide_drives": self._hide_drives,
            "unhide_drives": self._unhide_drives,
        }

        handler = tool_handlers.get(tool_name)
        if not handler:
            return {"error": f"Tool '{tool_name}' not implemented"}

        try:
            result = handler(parameters)
            self.conn.commit()
            return result
        except Exception as e:
            self.conn.rollback()
            return {"error": str(e)}

    # ==================== DRIVE TOOLS ====================

    def _list_drives(self, params: Dict) -> Dict:
        """List shared drives"""
        cursor = self.conn.cursor()

        # Drives accessible via either file permissions or drive memberships
        query = """
            SELECT DISTINCT d.* FROM drives d
            LEFT JOIN files f ON f.drive_id = d.id
            LEFT JOIN permissions p ON p.file_id = f.id AND (p.deleted = 0 OR p.deleted IS NULL)
            LEFT JOIN drive_memberships dm ON dm.drive_id = d.id
            WHERE (p.user_id = ? OR dm.user_id = ?)
        """

        # Add query filter if provided
        q_filter = params.get('q', '')
        if q_filter and 'name=' in q_filter:
            # Parse OR conditions: name='X' or name='Y'
            import re
            names = re.findall(r"name='([^']+)'", q_filter)
            if names:
                name_conditions = " OR ".join([f"d.name = '{name}'" for name in names])
                query += f" AND ({name_conditions})"

        cursor.execute(query, (self.current_user['id'], self.current_user['id']))
        drives = [dict(row) for row in cursor.fetchall()]

        return {"drives": drives}

    def _get_drive(self, params: Dict) -> Dict:
        """Get a specific drive"""
        drive_id = params['driveId']

        if not self.check_permission(drive_id, "reader"):
            return {"error": "Permission denied"}

        # Check drive restrictions
        error_msg = self.check_drive_restrictions(drive_id)
        if error_msg:
            return {"error": error_msg, "code": 403}

        cursor = self.conn.cursor()
        cursor.execute("SELECT * FROM drives WHERE id = ?", (drive_id,))
        drive = cursor.fetchone()

        if not drive:
            return {"error": "Drive not found"}

        return dict(drive)

    def _create_drive(self, params: Dict) -> Dict:
        """Create a new shared drive"""
        cursor = self.conn.cursor()

        drive_id = f"drive_{datetime.now().strftime('%Y%m%d%H%M%S')}"
        name = params['name']
        now = datetime.now().isoformat()

        cursor.execute("""
            INSERT INTO drives (id, name, created_time, modified_time, kind)
            VALUES (?, ?, ?, ?, 'drive#drive')
        """, (drive_id, name, now, now))

        # Grant organizer permission to creator
        perm_id = f"perm_{datetime.now().strftime('%Y%m%d%H%M%S')}"
        cursor.execute("""
            INSERT INTO permissions (id, drive_id, user_id, role, type, kind, inherited, created_time, display_name, deleted)
            VALUES (?, ?, ?, 'organizer', 'user', 'drive#permission', 0, ?, ?, 0)
        """, (perm_id, drive_id, self.current_user['id'], now,
              self.current_user.get('name', '')))

        # Mirror membership for shared drive access
        membership_id = f"dm_{datetime.now().strftime('%Y%m%d%H%M%S')}"
        cursor.execute(
            """
            INSERT INTO drive_memberships (id, drive_id, user_id, role, type, created_time)
            VALUES (?, ?, ?, 'organizer', 'user', ?)
            """,
            (membership_id, drive_id, self.current_user['id'], now),
        )

        self.conn.commit()

        return {"id": drive_id, "name": name}

    def _update_drives(self, params: Dict) -> Dict:
        """Update a drive"""
        drive_id = params['driveId']

        if not self.check_permission(drive_id, "organizer"):
            return {"error": "Permission denied - organizer role required"}

        cursor = self.conn.cursor()

        # Update name if provided
        if 'name' in params:
            cursor.execute(
                "UPDATE drives SET name = ? WHERE id = ?",
                (params['name'], drive_id)
            )

        if 'description' in params:
            cursor.execute(
                "UPDATE drives SET description = ? WHERE id = ?",
                (params['description'], drive_id)
            )

        return {"id": drive_id, "updated": True}

    def _delete_drive(self, params: Dict) -> Dict:
        """Delete a drive"""
        drive_id = params['driveId']

        if not self.check_permission(drive_id, "owner"):
            return {"error": "Permission denied"}

        cursor = self.conn.cursor()
        cursor.execute("DELETE FROM drives WHERE id = ?", (drive_id,))
        cursor.execute("DELETE FROM permissions WHERE file_id = ?", (drive_id,))
        self.conn.commit()

        return {"deleted": True}

    def _hide_drives(self, params: Dict) -> Dict:
        """Hide a shared drive"""
        drive_id = params.get("driveId")
        if not drive_id:
            return {"error": "driveId is required"}

        if not self.check_permission(drive_id, "organizer"):
            return {"error": "Permission denied"}

        cursor = self.conn.cursor()
        cursor.execute("UPDATE drives SET hidden = 1 WHERE id = ?", (drive_id,))
        self.conn.commit()
        return {"id": drive_id, "hidden": True}

    def _unhide_drives(self, params: Dict) -> Dict:
        """Unhide a shared drive"""
        drive_id = params.get("driveId")
        if not drive_id:
            return {"error": "driveId is required"}

        if not self.check_permission(drive_id, "organizer"):
            return {"error": "Permission denied"}

        cursor = self.conn.cursor()
        cursor.execute("UPDATE drives SET hidden = 0 WHERE id = ?", (drive_id,))
        self.conn.commit()
        return {"id": drive_id, "hidden": False}

    # ==================== FILE TOOLS ====================

    def _list_files(self, params: Dict) -> Dict:
        """List files"""
        cursor = self.conn.cursor()

        # Check drive restrictions if driveId is provided
        if 'driveId' in params:
            # Default corpora to 'drive' when targeting a specific shared drive
            params.setdefault('corpora', 'drive')
            error_msg = self.check_drive_restrictions(params['driveId'])
            if error_msg:
                return {"error": error_msg, "code": 403}

        query = """
            SELECT DISTINCT f.* FROM files f
            LEFT JOIN permissions p ON f.id = p.file_id AND (p.deleted = 0 OR p.deleted IS NULL)
            LEFT JOIN drive_memberships dm ON dm.drive_id = f.drive_id
            WHERE (p.user_id = ? OR dm.user_id = ? OR (p.email_address IS NOT NULL AND p.email_address = ?))
        """
        query_params = [self.current_user['id'], self.current_user['id'], self.current_user['email']]

        # Add drive filter
        if 'driveId' in params:
            query += " AND f.drive_id = ?"
            query_params.append(params['driveId'])

        # Add query filter
        if 'q' in params:
            q = params['q']
            # Parse simple query conditions
            if 'name=' in q or 'name contains' in q:
                if "name='" in q:
                    name = q.split("name='")[1].split("'")[0]
                    query += " AND f.name = ?"
                    query_params.append(name)
                elif "name contains '" in q:
                    name = q.split("name contains '")[1].split("'")[0]
                    query += " AND f.name LIKE ?"
                    query_params.append(f"%{name}%")

            if 'mimeType=' in q:
                mime = q.split("mimeType='")[1].split("'")[0]
                query += " AND f.mime_type = ?"
                query_params.append(mime)

            if "' in parents" in q:
                parent_id = q.split("'")[1]
                query += " AND f.parent_id = ?"
                query_params.append(parent_id)

        cursor.execute(query, query_params)
        files = [dict(row) for row in cursor.fetchall()]

        return {"files": files}

    def _get_file(self, params: Dict) -> Dict:
        """Get file metadata"""
        file_id = params['fileId']

        if not self.check_permission(file_id, "reader"):
            return {"error": "Permission denied"}

        cursor = self.conn.cursor()
        cursor.execute("SELECT * FROM files WHERE id = ?", (file_id,))
        file = cursor.fetchone()

        if not file:
            return {"error": "File not found"}

        return dict(file)

    def _export_files(self, params: Dict) -> Dict:
        """Export a Google Doc to an external MIME type (read-only)."""
        file_id = params['fileId']
        mime_type = params.get('mimeType')

        # Require read access
        if not self.check_permission(file_id, "reader"):
            return {"error": "Permission denied"}

        if not mime_type:
            return {"error": "mimeType is required"}

        # In this simulator we don't transform content; return a stub link
        export_link = f"https://example.com/export/{file_id}"

        return {
            "id": file_id,
            "mimeType": mime_type,
            "exportLink": export_link,
            "kind": "drive#file"
        }

    def _download_files(self, params: Dict) -> Dict:
        """Download file content (simulated)."""
        file_id = params.get('fileId')
        if not file_id:
            return {"error": "fileId is required"}

        if not self.check_permission(file_id, "reader"):
            return {"error": "Permission denied"}

        cursor = self.conn.cursor()
        cursor.execute("SELECT name, mime_type FROM files WHERE id = ?", (file_id,))
        row = cursor.fetchone()
        if not row:
            return {"error": "File not found"}

        # Simulated download payload
        return {
            "id": file_id,
            "name": row['name'],
            "mimeType": row['mime_type'],
            "content": f"Downloaded content for {file_id}"
        }

    def _create_file(self, params: Dict) -> Dict:
        """Create a new file"""
        cursor = self.conn.cursor()

        file_id = f"file_{datetime.now().strftime('%Y%m%d%H%M%S%f')}"
        name = params['name']
        mime_type = params.get('mimeType', 'application/octet-stream')
        drive_id = params.get('driveId')

        parents = params.get('parents', [])
        parent_id = parents[0] if parents else None

        # Check parent permission if specified
        if parent_id and not self.check_permission(parent_id, "writer"):
            return {"error": "Permission denied on parent"}

        # If drive_id not specified but parent_id is, inherit drive_id from parent
        if not drive_id and parent_id:
            cursor.execute("SELECT drive_id FROM files WHERE id = ?", (parent_id,))
            parent_row = cursor.fetchone()
            if parent_row:
                drive_id = parent_row['drive_id']

        cursor.execute("""
            INSERT INTO files (id, name, mime_type, drive_id, parent_id, created_by, created_time, modified_time, kind, space, trashed)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (file_id, name, mime_type, drive_id, parent_id,
              self.current_user['id'], datetime.now().isoformat(), datetime.now().isoformat(),
              'drive#file', 'drive', 0))

        # Grant owner permission to creator
        perm_id = f"perm_{datetime.now().strftime('%Y%m%d%H%M%S%f')}"
        cursor.execute("""
            INSERT INTO permissions (id, file_id, user_id, role, type, kind, inherited, created_time, display_name)
            VALUES (?, ?, ?, 'owner', 'user', 'drive#permission', 0, ?, ?)
        """, (perm_id, file_id, self.current_user['id'], datetime.now().isoformat(),
              self.current_user.get('name', '')))

        return {"id": file_id, "name": name, "mimeType": mime_type}

    def _update_files(self, params: Dict) -> Dict:
        """Update file metadata"""
        file_id = params['fileId']

        if not self.check_permission(file_id, "writer"):
            return {"error": "Permission denied"}

        cursor = self.conn.cursor()

        updates = []
        values = []

        if 'name' in params:
            updates.append("name = ?")
            values.append(params['name'])

        if 'description' in params:
            updates.append("description = ?")
            values.append(params['description'])

        # Handle moving files (addParents/removeParents)
        if 'addParents' in params:
            new_parent = params['addParents']
            updates.append("parent_id = ?")
            values.append(new_parent)

        if updates:
            cursor.execute(
                f"UPDATE files SET {', '.join(updates)}, modified_time = ? WHERE id = ?",
                values + [datetime.now().isoformat(), file_id]
            )
            self.conn.commit()

        return {"id": file_id, "updated": True}

    def _delete_files(self, params: Dict) -> Dict:
        """Delete a file"""
        file_id = params['fileId']

        if not self.check_permission(file_id, "owner"):
            return {"error": "Permission denied"}

        cursor = self.conn.cursor()
        cursor.execute("DELETE FROM files WHERE id = ?", (file_id,))
        cursor.execute("DELETE FROM permissions WHERE file_id = ?", (file_id,))
        cursor.execute("DELETE FROM comments WHERE file_id = ?", (file_id,))
        self.conn.commit()

        return {"deleted": True}

    def _copy_files(self, params: Dict) -> Dict:
        """Copy a file"""
        file_id = params['fileId']

        if not self.check_permission(file_id, "reader"):
            return {"error": "Permission denied"}

        cursor = self.conn.cursor()

        # Get original file
        cursor.execute("SELECT * FROM files WHERE id = ?", (file_id,))
        original = cursor.fetchone()

        if not original:
            return {"error": "File not found"}

        # Determine target drive/parent
        parents = params.get('parents', [])
        parent_id = parents[0] if parents else original['parent_id']

        target_drive_id = params.get('driveId')
        if not target_drive_id and parent_id:
            cursor.execute("SELECT drive_id FROM files WHERE id = ?", (parent_id,))
            parent_row = cursor.fetchone()
            if parent_row and parent_row['drive_id']:
                target_drive_id = parent_row['drive_id']
        if not target_drive_id:
            target_drive_id = original['drive_id']

        # Enforce drive restrictions for destination
        drive_check = self.check_drive_restrictions(target_drive_id)
        if drive_check:
            return {"error": drive_check, "code": 403}

        # Create copy
        new_id = f"file_{datetime.now().strftime('%Y%m%d%H%M%S%f')}_copy"
        name = params.get('name', original['name'] + ' (Copy)')

        cursor.execute("""
            INSERT INTO files (id, name, mime_type, drive_id, parent_id, created_by, created_time, modified_time, kind, space)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (new_id, name, original['mime_type'], target_drive_id, parent_id,
              self.current_user['id'], datetime.now().isoformat(), datetime.now().isoformat(),
              'drive#file', 'drive'))

        # Grant owner permission to copier
        perm_id = f"perm_{datetime.now().strftime('%Y%m%d%H%M%S%f')}"
        cursor.execute("""
            INSERT INTO permissions (id, file_id, user_id, role, type, kind, inherited, created_time, display_name)
            VALUES (?, ?, ?, 'owner', 'user', 'drive#permission', 0, ?, ?)
        """, (perm_id, new_id, self.current_user['id'], datetime.now().isoformat(),
              self.current_user.get('name', '')))

        return {"id": new_id, "name": name}

    # ==================== PERMISSION TOOLS ====================

    def _list_permission(self, params: Dict) -> Dict:
        """List permissions on a file"""
        file_id = params['fileId']

        if not self.check_permission(file_id, "reader"):
            return {"error": "Permission denied"}

        cursor = self.conn.cursor()
        cursor.execute(
            "SELECT * FROM permissions WHERE file_id = ?",
            (file_id,)
        )

        permissions = [dict(row) for row in cursor.fetchall()]
        return {"permissions": permissions}

    def _get_permission(self, params: Dict) -> Dict:
        """Get a specific permission"""
        file_id = params['fileId']
        perm_id = params.get('permissionId')

        if not self.check_permission(file_id, "reader"):
            return {"error": "Permission denied"}

        cursor = self.conn.cursor()

        if perm_id:
            cursor.execute(
                "SELECT * FROM permissions WHERE file_id = ? AND id = ?",
                (file_id, perm_id)
            )
            perm = cursor.fetchone()
            if not perm:
                return {"error": "Permission not found"}
            return dict(perm)
        else:
            # If no permissionId, return all permissions
            cursor.execute(
                "SELECT * FROM permissions WHERE file_id = ?",
                (file_id,)
            )
            permissions = [dict(row) for row in cursor.fetchall()]
            return {"permissions": permissions}

    def _create_permission(self, params: Dict) -> Dict:
        """Create a permission"""
        file_id = params['fileId']

        if not self.check_permission(file_id, "writer"):
            return {"error": "Permission denied"}

        cursor = self.conn.cursor()

        perm_id = f"perm_{datetime.now().strftime('%Y%m%d%H%M%S%f')}"
        role = params['role']
        perm_type = params['type']
        email = params.get('emailAddress')

        # Look up user_id and display_name from email if provided
        user_id = None
        display_name = None
        if email and perm_type == 'user':
            cursor.execute("SELECT id, display_name FROM users WHERE email = ?", (email,))
            user_row = cursor.fetchone()
            if user_row:
                user_id = user_row[0]
                display_name = user_row[1]

        created_time = datetime.now().isoformat()
        updated_time = created_time

        # Constraint: type='user' requires user_id and email_address must be NULL
        if perm_type == 'user':
            cursor.execute("""
                INSERT INTO permissions (id, file_id, user_id, role, type, kind, inherited,
                                         created_time, updated_time, display_name, deleted, allow_file_discovery)
                VALUES (?, ?, ?, ?, ?, 'drive#permission', 0, ?, ?, ?, 0, 0)
            """, (perm_id, file_id, user_id, role, perm_type,
                  created_time, updated_time, display_name))
        else:
            # For group/domain/anyone types
            cursor.execute("""
                INSERT INTO permissions (id, file_id, role, type, kind, inherited,
                                         created_time, updated_time, email_address, display_name, deleted)
                VALUES (?, ?, ?, ?, 'drive#permission', 0, ?, ?, ?, ?, 0)
            """, (perm_id, file_id, role, perm_type,
                  created_time, updated_time, email, display_name))

        self.conn.commit()

        return {"id": perm_id, "role": role, "type": perm_type}

    def _update_permission(self, params: Dict) -> Dict:
        """Update a permission"""
        file_id = params['fileId']
        perm_id = params['permissionId']

        if not self.check_permission(file_id, "writer"):
            return {"error": "Permission denied"}

        cursor = self.conn.cursor()

        if 'role' in params:
            cursor.execute("""
                UPDATE permissions
                SET role = ?, updated_time = ?
                WHERE id = ? AND file_id = ?
            """, (params['role'], datetime.now().isoformat(), perm_id, file_id))

        self.conn.commit()

        return {"id": perm_id, "updated": True}

    def _delete_permission(self, params: Dict) -> Dict:
        """Delete (mark deleted) a permission"""
        file_id = params['fileId']
        perm_id = params['permissionId']

        if not self.check_permission(file_id, "writer"):
            return {"error": "Permission denied"}

        cursor = self.conn.cursor()
        cursor.execute("""
            UPDATE permissions
            SET deleted = 1, updated_time = ?
            WHERE id = ? AND file_id = ?
        """, (datetime.now().isoformat(), perm_id, file_id))
        self.conn.commit()

        return {"deleted": True}

    # ==================== COMMENT TOOLS ====================

    def _list_comments(self, params: Dict) -> Dict:
        """List comments on a file"""
        file_id = params['fileId']

        if not self.check_permission(file_id, "reader"):
            return {"error": "Permission denied"}

        cursor = self.conn.cursor()
        cursor.execute(
            """
            SELECT * FROM comments
            WHERE file_id = ? AND (deleted = 0 OR deleted IS NULL)
            ORDER BY created_time DESC
            """,
            (file_id,)
        )

        comments = [dict(row) for row in cursor.fetchall()]
        return {"comments": comments}

    def _get_comments(self, params: Dict) -> Dict:
        """Get a specific comment"""
        file_id = params['fileId']
        comment_id = params['commentId']

        if not self.check_permission(file_id, "reader"):
            return {"error": "Permission denied"}

        cursor = self.conn.cursor()
        cursor.execute(
            """
            SELECT * FROM comments
            WHERE id = ? AND file_id = ? AND (deleted = 0 OR deleted IS NULL)
            """,
            (comment_id, file_id)
        )

        comment = cursor.fetchone()
        if not comment:
            return {"error": "Comment not found"}

        return dict(comment)

    def _create_comments(self, params: Dict) -> Dict:
        """Create a comment"""
        file_id = params['fileId']
        content = params['content']

        if not self.check_permission(file_id, "commenter"):
            return {"error": "Permission denied"}

        cursor = self.conn.cursor()

        comment_id = f"comment_{datetime.now().strftime('%Y%m%d%H%M%S%f')}"

        cursor.execute("""
            INSERT INTO comments (id, file_id, author_id, content, created_time, modified_time, kind, deleted)
            VALUES (?, ?, ?, ?, ?, ?, 'drive#comment', 0)
        """, (comment_id, file_id, self.current_user['id'], content,
              datetime.now().isoformat(), datetime.now().isoformat()))

        self.conn.commit()

        return {"id": comment_id, "content": content}

    def _update_comments(self, params: Dict) -> Dict:
        """Update a comment"""
        file_id = params['fileId']
        comment_id = params['commentId']

        if not self.check_permission(file_id, "commenter"):
            return {"error": "Permission denied"}

        cursor = self.conn.cursor()

        if 'content' in params:
            cursor.execute("""
                UPDATE comments
                SET content = ?, modified_time = ?
                WHERE id = ? AND file_id = ? AND author_id = ?
            """, (params['content'], datetime.now().isoformat(),
                  comment_id, file_id, self.current_user['id']))

        return {"id": comment_id, "updated": True}

    def _delete_comments(self, params: Dict) -> Dict:
        """Delete a comment"""
        file_id = params['fileId']
        comment_id = params['commentId']

        if not self.check_permission(file_id, "commenter"):
            return {"error": "Permission denied"}

        cursor = self.conn.cursor()
        cursor.execute("""
            UPDATE comments
            SET deleted = 1, modified_time = ?
            WHERE id = ? AND file_id = ? AND author_id = ?
        """, (datetime.now().isoformat(), comment_id, file_id, self.current_user['id']))
        self.conn.commit()

        return {"deleted": True}

    def close(self):
        """Close database connection"""
        if self.conn:
            self.conn.close()

    def _get_changes_start_page_token(self, params: Dict) -> Dict:
        """Get the starting page token for tracking changes"""
        cursor = self.conn.cursor()

        # Get drive_id if provided
        drive_id = params.get('driveId')

        # Check drive restrictions if driveId is provided
        if drive_id:
            error_msg = self.check_drive_restrictions(drive_id)
            if error_msg:
                return {"error": error_msg, "code": 403}

        # Determine scope
        if drive_id:
            scope = f"drive:{drive_id}"
        else:
            scope = f"user:{self.current_user['id']}"

        # Get the latest token for this scope
        cursor.execute("""
            SELECT last_token FROM change_tokens
            WHERE scope = ?
        """, (scope,))

        row = cursor.fetchone()
        if row:
            start_token = row['last_token']
        else:
            # Generate initial token based on latest change
            cursor.execute("""
                SELECT MAX(token) as latest FROM changes
            """)
            latest = cursor.fetchone()
            if latest and latest['latest']:
                start_token = latest['latest']
            else:
                # No changes yet, start from 1
                start_token = "1"

            # Save it for future use
            cursor.execute("""
                INSERT OR REPLACE INTO change_tokens (scope, last_token)
                VALUES (?, ?)
            """, (scope, start_token))
            self.conn.commit()

        return {
            "startPageToken": start_token,
            "kind": "drive#startPageToken"
        }

    def _list_changes(self, params: Dict) -> Dict:
        """List changes to files since a given token"""
        cursor = self.conn.cursor()

        page_token = params.get('pageToken', '0')  # Default to '0' to list all changes

        page_size = params.get('pageSize', 100)
        drive_id = params.get('driveId')

        # Check drive restrictions if driveId is provided
        if drive_id:
            error_msg = self.check_drive_restrictions(drive_id)
            if error_msg:
                return {"error": error_msg, "code": 403}

        # Build query to get changes after the given token
        query = """
            SELECT * FROM changes
            WHERE token > ?
        """
        query_params = [page_token]

        # Filter by drive if specified
        if drive_id:
            query += " AND drive_id = ?"
            query_params.append(drive_id)

        # Only show changes for files the user has access to
        query += """
            AND (file_id IS NULL OR file_id IN (
                SELECT DISTINCT f.id FROM files f
                JOIN permissions p ON p.file_id = f.id
                WHERE p.user_id = ?
            ))
        """
        query_params.append(self.current_user['id'])

        query += " ORDER BY token LIMIT ?"
        query_params.append(page_size)

        cursor.execute(query, query_params)
        changes = [dict(row) for row in cursor.fetchall()]

        # Format changes for API response
        formatted_changes = []
        for change in changes:
            change_obj = {
                "kind": "drive#change",
                "type": change['change_type'],
                "time": change['change_time'],
                "removed": bool(change['removed']),
                "changeType": change['change_type']
            }

            # Add file info if present
            if change['file_id']:
                change_obj['fileId'] = change['file_id']

                # Get file details
                cursor.execute("SELECT * FROM files WHERE id = ?", (change['file_id'],))
                file_row = cursor.fetchone()
                if file_row:
                    change_obj['file'] = dict(file_row)

            # Add drive info if present
            if change['drive_id']:
                change_obj['driveId'] = change['drive_id']

            formatted_changes.append(change_obj)

        # Get the latest token from the results
        new_page_token = changes[-1]['token'] if changes else page_token

        return {
            "kind": "drive#changeList",
            "changes": formatted_changes,
            "newStartPageToken": new_page_token,
            "nextPageToken": new_page_token if len(changes) == page_size else None
        }

    # ==================== LABEL TOOLS ====================

    def _list_files_labels(self, params: Dict) -> Dict:
        """List all labels applied to a file"""
        file_id = params.get('fileId')
        if not file_id:
            return {"error": "fileId is required"}

        # Check permission
        if not self.check_permission(file_id, "reader"):
            return {"error": "Permission denied"}

        cursor = self.conn.cursor()

        # Get all labels for this file
        cursor.execute("""
            SELECT fl.*, l.name, l.key, l.type
            FROM file_labels fl
            JOIN labels l ON l.id = fl.label_id
            WHERE fl.file_id = ?
        """, (file_id,))

        file_labels = cursor.fetchall()

        # Format labels
        labels = []
        for fl in file_labels:
            label_data = {
                "id": fl['label_id'],
                "name": fl['name'],
                "key": fl['key'],
                "type": fl['type']
            }

            # Add value based on type
            if fl['type'] == 'string' and fl['value_string']:
                label_data['value'] = fl['value_string']
            elif fl['type'] == 'number' and fl['value_number']:
                label_data['value'] = fl['value_number']
            elif fl['type'] == 'boolean' and fl['value_boolean'] is not None:
                label_data['value'] = fl['value_boolean']
            elif fl['type'] == 'date' and fl['value_date']:
                label_data['value'] = fl['value_date']
            elif fl['type'] == 'enum' and fl['value_enum']:
                label_data['value'] = fl['value_enum']

            labels.append(label_data)

        return {
            "kind": "drive#labelList",
            "labels": labels
        }

    def _modify_files_labels(self, params: Dict) -> Dict:
        """Apply or modify labels on a file"""
        file_id = params.get('fileId')
        label_id = params.get('labelId')
        fields = params.get('fields', {})

        if not file_id:
            return {"error": "fileId is required"}
        if not label_id:
            return {"error": "labelId is required"}

        # Check permission (need writer to modify labels)
        if not self.check_permission(file_id, "writer"):
            return {"error": "Permission denied"}

        cursor = self.conn.cursor()

        # Verify label exists
        cursor.execute("SELECT * FROM labels WHERE id = ?", (label_id,))
        label = cursor.fetchone()
        if not label:
            return {"error": f"Label not found: {label_id}"}

        # Check if file-label association exists
        cursor.execute("""
            SELECT * FROM file_labels
            WHERE file_id = ? AND label_id = ?
        """, (file_id, label_id))
        existing = cursor.fetchone()

        now = datetime.now().isoformat()

        # Prepare values based on label type
        value_string = None
        value_number = None
        value_boolean = None
        value_date = None
        value_enum = None

        if isinstance(fields, dict) and 'value' in fields:
            value = fields['value']
            if label['type'] == 'string':
                value_string = str(value)
            elif label['type'] == 'number':
                value_number = float(value)
            elif label['type'] == 'boolean':
                value_boolean = bool(value)
            elif label['type'] == 'date':
                value_date = value
            elif label['type'] == 'enum':
                value_enum = str(value)

        if existing:
            # Update existing label
            cursor.execute("""
                UPDATE file_labels SET
                    value_string = ?,
                    value_number = ?,
                    value_boolean = ?,
                    value_date = ?,
                    value_enum = ?
                WHERE file_id = ? AND label_id = ?
            """, (value_string, value_number, value_boolean, value_date, value_enum,
                  file_id, label_id))
        else:
            # Create new file-label association
            from uuid import uuid4
            fl_id = uuid4().hex.upper()

            cursor.execute("""
                INSERT INTO file_labels (
                    id, file_id, label_id,
                    value_string, value_number, value_boolean, value_date, value_enum,
                    created_time
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (fl_id, file_id, label_id,
                  value_string, value_number, value_boolean, value_date, value_enum,
                  now))

        self.conn.commit()

        return {
            "kind": "drive#label",
            "id": label_id,
            "fileId": file_id,
            "applied": True
        }

    # ==================== APP TOOLS ====================

    def _get_app(self, params: Dict) -> Dict:
        """Get information about a specific app"""
        app_id = params.get('appId')
        if not app_id:
            return {"error": "appId is required"}

        cursor = self.conn.cursor()
        cursor.execute("""
            SELECT * FROM apps WHERE id = ?
        """, (app_id,))

        app = cursor.fetchone()
        if not app:
            return {"error": f"App not found: {app_id}"}

        return dict(app)

    def _list_apps(self, params: Dict) -> Dict:
        """List available apps"""
        cursor = self.conn.cursor()

        # Get page size
        page_size = params.get('pageSize', 100)

        # Get apps from database
        cursor.execute("""
            SELECT * FROM apps
            LIMIT ?
        """, (page_size,))

        apps = [dict(row) for row in cursor.fetchall()]

        return {
            "kind": "drive#appList",
            "apps": apps
        }

    # ==================== ACCOUNT & CHANNELS TOOLS ====================

    def _get_about(self, params: Dict) -> Dict:
        """Get information about the user's account and storage"""
        cursor = self.conn.cursor()

        # Get user info
        user = self.current_user

        # Get storage usage (sum of all file sizes user owns)
        cursor.execute("""
            SELECT COALESCE(SUM(f.size_bytes), 0) as used_bytes
            FROM files f
            JOIN file_owners fo ON fo.file_id = f.id
            WHERE fo.user_id = ?
        """, (user['id'],))

        storage = cursor.fetchone()
        used_bytes = storage['used_bytes'] if storage else 0

        # Return about information
        return {
            "kind": "drive#about",
            "user": {
                "kind": "drive#user",
                "displayName": user.get('display_name', user['email']),
                "emailAddress": user['email'],
                "me": True
            },
            "storageQuota": {
                "limit": "1099511627776",  # 1TB in bytes
                "usage": str(used_bytes),
                "usageInDrive": str(used_bytes),
                "usageInDriveTrash": "0"
            }
        }

    def _watch_files(self, params: Dict) -> Dict:
        """Create a watch channel for file changes"""
        file_id = params.get('fileId')
        channel_id = params.get('channelId')
        address = params.get('address')

        if not file_id:
            return {"error": "fileId is required"}
        if not channel_id:
            return {"error": "channelId is required"}
        if not address:
            return {"error": "address (webhook URL) is required"}

        # Check permission
        if not self.check_permission(file_id, "reader"):
            return {"error": "Permission denied"}

        cursor = self.conn.cursor()

        # Create channel record
        expiration = int(datetime.now().timestamp() * 1000) + (24 * 60 * 60 * 1000)  # 24 hours
        resource_id = hashlib.sha256(f"{file_id}{channel_id}".encode()).hexdigest()[:32]

        cursor.execute("""
            INSERT OR REPLACE INTO channels (id, resource_id, resource_uri, token, expiration, type, address)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (channel_id, resource_id, f"files/{file_id}", None, expiration, "webhook", address))

        self.conn.commit()

        return {
            "kind": "api#channel",
            "id": channel_id,
            "resourceId": resource_id,
            "resourceUri": f"https://www.googleapis.com/drive/v3/files/{file_id}",
            "token": None,
            "expiration": str(expiration)
        }

    def _stop_channels(self, params: Dict) -> Dict:
        """Stop a watch channel"""
        # This tool stops all channels or specific channel
        # For simplicity, we'll just return success
        cursor = self.conn.cursor()

        channel_id = params.get('id')
        resource_id = params.get('resourceId')

        if channel_id:
            cursor.execute("DELETE FROM channels WHERE id = ?", (channel_id,))
        elif resource_id:
            cursor.execute("DELETE FROM channels WHERE resource_id = ?", (resource_id,))
        else:
            # Stop all channels for this user
            cursor.execute("DELETE FROM channels")

        self.conn.commit()

        return {
            "kind": "drive#channel",
            "stopped": True
        }

    def cleanup(self):
        """Remove the task-specific database"""
        self.close()
        if os.path.exists(self.db_path):
            os.remove(self.db_path)
            print(f"🧹 Cleaned up task database: {self.db_path}")


# ==================== TEST HELPER ====================

def test_simulator():
    """Test the simulator with a sample workflow"""
    print("\n" + "=" * 60)
    print("TESTING LOCAL GDRIVE SIMULATOR")
    print("=" * 60)

    # Create simulator
    sim = GDriveLocalSimulator("test_001")

    # Clone database
    if not sim.clone_database():
        return

    # Set auth token (use a token from the seed data)
    # This token should correspond to a user in the users table
    token = "user_token_from_users_table"

    if not sim.set_auth_token(token):
        print("⚠️  Using first user from database...")
        # Get first user
        cursor = sim.conn.cursor()
        cursor.execute("SELECT auth_token FROM users LIMIT 1")
        user = cursor.fetchone()
        if user:
            sim.set_auth_token(user['auth_token'])

    # Test: List drives
    print("\n--- Test: List Drives ---")
    result = sim.execute_tool("list_drives", {})
    print(f"Found {len(result.get('drives', []))} drives")

    # Test: Create a file
    print("\n--- Test: Create File ---")
    result = sim.execute_tool("create_file", {
        "name": "Test Document",
        "mimeType": "application/vnd.google-apps.document"
    })
    print(f"Created file: {result}")

    # Test: Add comment
    if 'id' in result:
        file_id = result['id']
        print("\n--- Test: Add Comment ---")
        comment_result = sim.execute_tool("create_comments", {
            "fileId": file_id,
            "content": "This is a test comment"
        })
        print(f"Added comment: {comment_result}")

    # Cleanup
    sim.cleanup()
    print("\n✅ Test completed!")


if __name__ == "__main__":
    test_simulator()
