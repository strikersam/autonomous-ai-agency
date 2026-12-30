# Backlog Item JSON Schema

This document defines the JSON schema for routine backlog items in the project management system.

## Schema Definition

```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "$id": "backlog_item_schema.json",
  "title": "Backlog Item",
  "description": "A schema for routine backlog items",
  "type": "object",
  "required": ["id", "title", "description", "owner", "priority", "status", "created_at"],
  "properties": {
    "id": {
      "type": "string",
      "description": "Unique identifier for the backlog item",
      "pattern": "^[a-zA-Z0-9_-]+$"
    },
    "title": {
      "type": "string",
      "description": "Short title summarizing the backlog item",
      "minLength": 1,
      "maxLength": 200
    },
    "description": {
      "type": "string",
      "description": "Detailed description of the backlog item",
      "minLength": 1
    },
    "owner": {
      "type": "string",
      "description": "Owner/team responsible for the backlog item",
      "minLength": 1
    },
    "priority": {
      "type": "string",
      "description": "Priority level of the backlog item",
      "enum": ["low", "medium", "high", "critical"]
    },
    "status": {
      "type": "string",
      "description": "Current status of the backlog item",
      "enum": ["backlog", "todo", "in_progress", "review", "done", "blocked"]
    },
    "created_at": {
      "type": "string",
      "format": "date-time",
      "description": "ISO 8601 timestamp when the item was created"
    },
    "due_date": {
      "type": "string",
      "format": "date",
      "description": "ISO 8601 date when the item is due (optional)"
    }
  },
  "additionalProperties": false
}
```

## Field Descriptions

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `id` | string | Yes | Unique identifier (alphanumeric, underscores, hyphens) |
| `title` | string | Yes | Short title (1-200 characters) |
| `description` | string | Yes | Detailed description |
| `owner` | string | Yes | Owner or team responsible |
| `priority` | string | Yes | One of: `low`, `medium`, `high`, `critical` |
| `status` | string | Yes | One of: `backlog`, `todo`, `in_progress`, `review`, `done`, `blocked` |
| `created_at` | string | Yes | ISO 8601 datetime |
| `due_date` | string | No | ISO 8601 date |

## Examples

### Valid Backlog Item

```json
{
  "id": "feat-user-auth",
  "title": "Implement user authentication system",
  "description": "Create a secure authentication system with email/password and OAuth2 support",
  "owner": "auth-team",
  "priority": "high",
  "status": "todo",
  "created_at": "2024-01-15T10:30:00Z",
  "due_date": "2024-02-28"
}
```

### Valid Backlog Item (Minimal)

```json
{
  "id": "bug-login-error",
  "title": "Fix login error on mobile devices",
  "description": "Users are experiencing a 500 error when attempting to login from mobile browsers",
  "owner": "frontend-team",
  "priority": "critical",
  "status": "in_progress",
  "created_at": "2024-01-16T14:22:00Z"
}
```

### Valid Backlog Item (Blocked Status)

```json
{
  "id": "infra-db-migration",
  "title": "Migrate database to PostgreSQL 15",
  "description": "Upgrade the production database to PostgreSQL 15 for improved performance and features",
  "owner": "infrastructure-team",
  "priority": "medium",
  "status": "blocked",
  "created_at": "2024-01-10T09:00:00Z",
  "due_date": "2024-03-15"
}
```

## Changelog

### 2024-01-17 - Documentation
- Created `docs/backlog_schema.md` with JSON schema definition for routine backlog items
- Added field descriptions and valid JSON examples
