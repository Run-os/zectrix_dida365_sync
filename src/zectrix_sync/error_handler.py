import logging
import time
from functools import wraps

logger = logging.getLogger(__name__)


class AuthError(Exception):
    """认证/授权失败：不应重试，需要中止本轮同步"""
    pass


def retry_on_error(max_retries=3, retry_interval=1, backoff_factor=2,
                   retryable_exceptions=None):
    """
    错误重试装饰器（仅用于幂等的读操作）

    Args:
        max_retries: 最大重试次数
        retry_interval: 初始重试间隔（秒）
        backoff_factor: 退避因子
        retryable_exceptions: 可重试的异常类型列表
    """
    if retryable_exceptions is None:
        retryable_exceptions = (Exception,)

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            retries = 0
            current_interval = retry_interval

            while retries < max_retries:
                try:
                    return func(*args, **kwargs)
                except AuthError:
                    # 认证失败重试没有意义，直接抛出
                    raise
                except retryable_exceptions as e:
                    retries += 1
                    if retries >= max_retries:
                        logger.error(
                            f"达到最大重试次数 {max_retries}，操作失败: {str(e)}")
                        raise

                    logger.warning(
                        f"操作失败，{current_interval}秒后重试 "
                        f"({retries}/{max_retries}): {str(e)}")
                    time.sleep(current_interval)
                    current_interval *= backoff_factor
        return wrapper
    return decorator


def handle_api_error(func):
    """
    读接口错误处理装饰器

    401 视为认证失效，抛 AuthError 让上层中止本轮；
    其他 4xx 记录后返回 None；5xx 抛出交给重试。
    """
    @wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except AuthError:
            raise
        except Exception as e:
            if hasattr(e, 'response') and e.response is not None:
                status_code = e.response.status_code
                if status_code == 401:
                    logger.error("认证失效 (401)，请检查 DIDA_TOKEN / API_KEY")
                    raise AuthError(f"401 Unauthorized: {str(e)}") from e
                if 400 <= status_code < 500:
                    # 4xx错误：记录并跳过
                    logger.error(f"API错误 (4xx): {status_code} - {str(e)}")
                    return None
                elif 500 <= status_code < 600:
                    # 5xx错误：抛出异常，让重试机制处理
                    logger.error(f"API错误 (5xx): {status_code} - {str(e)}")
                    raise

            # 其他错误：抛出异常
            logger.error(f"未知错误: {str(e)}")
            raise
    return wrapper


def handle_write_error(func):
    """
    写接口错误处理装饰器

    写操作（创建/更新/完成/删除）不重试：这些接口非幂等，
    重试可能造成重复创建或状态翻转。失败一律返回 None 并由调用方记账。
    """
    @wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except AuthError:
            raise
        except Exception as e:
            if hasattr(e, 'response') and e.response is not None:
                status_code = e.response.status_code
                body = str(getattr(e.response, 'text', ''))[:200]
                if status_code == 401:
                    logger.error("认证失效 (401)，请检查 DIDA_TOKEN / API_KEY")
                    raise AuthError(f"401 Unauthorized: {str(e)}") from e
                logger.error(
                    f"写操作失败 ({status_code}): {str(e)} | 响应: {body}")
            else:
                logger.error(f"写操作失败: {str(e)}")
            return None
    return wrapper
