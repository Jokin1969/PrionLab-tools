-- The PrionRead tables as Sequelize created them (prionread/backend/models),
-- for the native-API tests. Production already has them; nothing here runs there.
CREATE EXTENSION IF NOT EXISTS pgcrypto;
DO $$ BEGIN CREATE TYPE enum_users_role AS ENUM ('admin','student'); EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN CREATE TYPE enum_user_articles_status AS ENUM ('pending','read','summarized','evaluated'); EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN CREATE TYPE enum_notification_rules_type AS ENUM ('articles_remaining','articles_percentage'); EXCEPTION WHEN duplicate_object THEN NULL; END $$;
CREATE TABLE IF NOT EXISTS users (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), name varchar(255) NOT NULL, email varchar(255) NOT NULL UNIQUE,
  password varchar(255) NOT NULL, role enum_users_role DEFAULT 'student', photo_url varchar(255), year_started integer,
  welcome_email_sent_at timestamptz, admin_set_password varchar(255),
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS articles (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), title text NOT NULL, authors text, year integer, journal text,
  doi text UNIQUE, pubmed_id varchar(255) UNIQUE, abstract text, tags varchar(255)[] DEFAULT '{}',
  is_milestone boolean DEFAULT false, is_flagged boolean DEFAULT false, color_label varchar(255),
  priority integer DEFAULT 3, dropbox_path text, dropbox_link text, pdf_pages integer,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS user_articles (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  article_id uuid NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
  status enum_user_articles_status DEFAULT 'pending', read_date date, summary_date date, evaluation_date date,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (user_id, article_id));
CREATE TABLE IF NOT EXISTS article_ratings (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  article_id uuid NOT NULL REFERENCES articles(id) ON DELETE CASCADE, rating integer NOT NULL, comment text,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (user_id, article_id));
CREATE TABLE IF NOT EXISTS article_summaries (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), user_article_id uuid NOT NULL REFERENCES user_articles(id) ON DELETE CASCADE,
  content text NOT NULL, is_ai_generated boolean DEFAULT false,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS evaluations (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), user_article_id uuid NOT NULL REFERENCES user_articles(id) ON DELETE CASCADE,
  questions jsonb NOT NULL, answers jsonb, score double precision, passed boolean,
  created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS bonus_allocations (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), user_id uuid NOT NULL, task_type varchar(30) NOT NULL DEFAULT 'other',
  description text NOT NULL, minutes integer NOT NULL, created_by uuid,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS bonus_credits (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), user_id uuid NOT NULL, article_id uuid, pages integer NOT NULL DEFAULT 0,
  minutes_earned integer NOT NULL, note text, notified_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (user_id, article_id));
CREATE TABLE IF NOT EXISTS notification_rules (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), type enum_notification_rules_type NOT NULL, threshold integer NOT NULL,
  target_user_id uuid, is_active boolean DEFAULT true, label varchar(255),
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS notification_logs (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), rule_id uuid, user_id uuid, sent_date date,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now());
