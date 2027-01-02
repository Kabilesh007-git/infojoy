package redis

import (
	"bufio"
	"fmt"
	"io"
	"net"
	"strconv"
	"strings"
	"sync"
	"time"
)

// Client is a minimal, zero-dependency RESP2 Redis client compatible with INFOJOY's job_store.py keys.
type Client struct {
	addr    string
	mu      sync.Mutex
	conn    net.Conn
	reader  *bufio.Reader
	timeout time.Duration
}

// NewClient creates a Redis client targeting host:port.
func NewClient(addr string, timeout time.Duration) *Client {
	if timeout <= 0 {
		timeout = 2 * time.Second
	}
	return &Client{addr: addr, timeout: timeout}
}

func (c *Client) ensureConn() error {
	if c.conn != nil {
		return nil
	}
	conn, err := net.DialTimeout("tcp", c.addr, c.timeout)
	if err != nil {
		return err
	}
	c.conn = conn
	c.reader = bufio.NewReader(conn)
	return nil
}

func (c *Client) resetConn() {
	if c.conn != nil {
		_ = c.conn.Close()
		c.conn = nil
		c.reader = nil
	}
}

func (c *Client) Do(args ...string) (string, error) {
	c.mu.Lock()
	defer c.mu.Unlock()

	if err := c.ensureConn(); err != nil {
		return "", err
	}
	_ = c.conn.SetDeadline(time.Now().Add(c.timeout))

	var sb strings.Builder
	sb.WriteString(fmt.Sprintf("*%d\r\n", len(args)))
	for _, a := range args {
		sb.WriteString(fmt.Sprintf("$%d\r\n%s\r\n", len(a), a))
	}
	if _, err := io.WriteString(c.conn, sb.String()); err != nil {
		c.resetConn()
		return "", err
	}

	line, err := c.reader.ReadString('\n')
	if err != nil {
		c.resetConn()
		return "", err
	}
	line = strings.TrimRight(line, "\r\n")
	if len(line) == 0 {
		return "", io.ErrUnexpectedEOF
	}

	switch line[0] {
	case '+', ':':
		return line[1:], nil
	case '-':
		return "", fmt.Errorf("redis error: %s", line[1:])
	case '$':
		n, err := strconv.Atoi(line[1:])
		if err != nil {
			return "", err
		}
		if n < 0 {
			return "", nil
		}
		buf := make([]byte, n+2)
		if _, err := io.ReadFull(c.reader, buf); err != nil {
			c.resetConn()
			return "", err
		}
		return string(buf[:n]), nil
	default:
		return line, nil
	}
}

func (c *Client) Ping() error {
	_, err := c.Do("PING")
	return err
}

func (c *Client) SetEX(key string, ttlSec int, val string) error {
	_, err := c.Do("SETEX", key, strconv.Itoa(ttlSec), val)
	return err
}

func (c *Client) Exists(key string) (bool, error) {
	res, err := c.Do("EXISTS", key)
	if err != nil {
		return false, err
	}
	return res == "1", nil
}

func (c *Client) LPop(key string) (string, error) {
	return c.Do("LPOP", key)
}

func (c *Client) ZAdd(key string, score float64, member string) error {
	_, err := c.Do("ZADD", key, strconv.FormatFloat(score, 'f', 6, 64), member)
	return err
}

func (c *Client) Expire(key string, ttlSec int) error {
	_, err := c.Do("EXPIRE", key, strconv.Itoa(ttlSec))
	return err
}
