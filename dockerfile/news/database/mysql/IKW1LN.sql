-- 新疆大学新闻按栏目及原始网址分别归档，执行前备份 news_spider。
-- 作者：PYN。适用档案管理端 MySQL；不接入 Liquibase，不改写历史迁移。
USE `archive-5.0.1`;

DROP PROCEDURE IF EXISTS IKW1LN_news_category;
DELIMITER $$
CREATE PROCEDURE IKW1LN_news_category()
BEGIN
    DECLARE column_count INT DEFAULT 0;
    DECLARE index_count INT DEFAULT 0;

    SELECT COUNT(*) INTO index_count
      FROM (
        SELECT INDEX_NAME
          FROM information_schema.STATISTICS
         WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'news_spider'
           AND NON_UNIQUE = 0 AND INDEX_NAME <> 'idx_url'
         GROUP BY INDEX_NAME
        HAVING COUNT(*) = 1 AND MAX(COLUMN_NAME) = 'url'
      ) AS other_url_indexes;
    IF index_count > 0 THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = '存在未核实的网址唯一索引，请先核对现场结构';
    END IF;

    SELECT COUNT(*) INTO column_count
      FROM information_schema.COLUMNS
     WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'news_spider'
       AND COLUMN_NAME = 'category_key';
    IF column_count = 0 THEN
        ALTER TABLE news_spider
            ADD COLUMN category_key VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin
                NOT NULL DEFAULT '' COMMENT '来源栏目短码';
    ELSEIF NOT EXISTS (
        SELECT 1 FROM information_schema.COLUMNS
         WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'news_spider'
           AND COLUMN_NAME = 'category_key' AND DATA_TYPE = 'varchar'
           AND CHARACTER_MAXIMUM_LENGTH = 16 AND CHARACTER_SET_NAME = 'ascii'
           AND COLLATION_NAME = 'ascii_bin' AND IS_NULLABLE = 'NO'
    ) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = '既有栏目短码字段结构不匹配，已停止迁移';
    END IF;

    -- 仅给五栏目既有记录回填新短码，原文、分类号及归档回写编号保持原值。
    UPDATE news_spider
       SET category_key = CASE JSON_UNQUOTE(JSON_EXTRACT(IF(JSON_VALID(dict_), dict_, '{}'), '$."所属栏目"'))
           WHEN '新大头条' THEN 'xdtt'
           WHEN '校园经纬' THEN 'xyjw'
           WHEN '通知公告' THEN 'tzgg'
           WHEN '媒体新大' THEN 'mtxd'
           WHEN '印象新大' THEN 'yxxd'
           ELSE '' END
     WHERE category_key = ''
       AND JSON_UNQUOTE(JSON_EXTRACT(IF(JSON_VALID(dict_), dict_, '{}'), '$."所属栏目"'))
           IN ('新大头条', '校园经纬', '通知公告', '媒体新大', '印象新大');

    SELECT COUNT(*) INTO index_count
      FROM information_schema.STATISTICS
     WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'news_spider'
       AND INDEX_NAME = 'idx_url_category';
    IF index_count = 0 THEN
        ALTER TABLE news_spider ADD UNIQUE KEY idx_url_category (url, category_key);
    ELSEIF index_count <> 2 OR NOT EXISTS (
        SELECT 1 FROM information_schema.STATISTICS
         WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'news_spider'
           AND INDEX_NAME = 'idx_url_category' AND NON_UNIQUE = 0
           AND SEQ_IN_INDEX = 1 AND COLUMN_NAME = 'url' AND SUB_PART IS NULL
    ) OR NOT EXISTS (
        SELECT 1 FROM information_schema.STATISTICS
         WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'news_spider'
           AND INDEX_NAME = 'idx_url_category' AND NON_UNIQUE = 0
           AND SEQ_IN_INDEX = 2 AND COLUMN_NAME = 'category_key' AND SUB_PART IS NULL
    ) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = '既有栏目网址联合索引不匹配，已停止迁移';
    END IF;

    SELECT COUNT(*) INTO index_count
      FROM information_schema.STATISTICS
     WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'news_spider'
       AND INDEX_NAME = 'idx_url';
    IF index_count > 0 THEN
        IF index_count <> 1 OR NOT EXISTS (
            SELECT 1 FROM information_schema.STATISTICS
             WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'news_spider'
               AND INDEX_NAME = 'idx_url' AND NON_UNIQUE = 0
               AND COLUMN_NAME = 'url' AND SUB_PART IS NULL
        ) THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = '既有网址索引不匹配，已停止迁移';
        END IF;
        ALTER TABLE news_spider DROP INDEX idx_url;
    END IF;
END$$
DELIMITER ;
CALL IKW1LN_news_category();
DROP PROCEDURE IKW1LN_news_category;
