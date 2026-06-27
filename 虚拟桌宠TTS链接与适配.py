# edge_tts_server_complete_fixed.py
import asyncio
import tempfile
import os
import time
import hashlib
import threading
import base64
from flask import Flask, request, send_file, jsonify, Response
from flask_cors import CORS
import edge_tts

app = Flask(__name__)
CORS(app)

# ==================== 配置 ====================
processing_lock = threading.Lock()
current_client = None
last_request_time = 0

# 语音缓存
speech_cache = {}
CACHE_SIZE = 100

def get_cache_key(text, voice):
    return f"{voice}:{hashlib.md5(text.encode()).hexdigest()}"

# ==================== 核心TTS函数（带重试和超时） ====================
async def generate_speech_async(text, voice):
    """生成语音 - 带重试机制和超时"""
    temp_file = tempfile.NamedTemporaryFile(delete=False, suffix='.mp3')
    temp_file.close()
    
    print(f"🔊 生成语音: voice={voice}, text={text[:20]}...")
    
    max_retries = 3
    for attempt in range(max_retries):
        try:
            print(f"尝试 {attempt + 1}/{max_retries}")
            
            # 使用edge_tts
            tts = edge_tts.Communicate(text=text, voice=voice)
            
            # 设置超时（秒）
            try:
                await asyncio.wait_for(tts.save(temp_file.name), timeout=30.0)
            except asyncio.TimeoutError:
                print(f"❌ 超时，重试中...")
                if os.path.exists(temp_file.name):
                    os.unlink(temp_file.name)
                continue
            
            # 检查文件是否生成成功
            if os.path.exists(temp_file.name):
                file_size = os.path.getsize(temp_file.name)
                if file_size > 100:  # 检查文件大小是否合理
                    with open(temp_file.name, 'rb') as f:
                        audio_data = f.read()
                    
                    print(f"✅ 语音生成成功 ({len(audio_data)} 字节)")
                    os.unlink(temp_file.name)
                    return audio_data
                else:
                    print(f"❌ 文件太小 ({file_size} 字节)，可能生成失败")
                    if os.path.exists(temp_file.name):
                        os.unlink(temp_file.name)
            
            # 如果失败，等待后重试
            if attempt < max_retries - 1:
                wait_time = 2 ** attempt  # 指数退避
                print(f"等待 {wait_time} 秒后重试...")
                await asyncio.sleep(wait_time)
                
        except Exception as e:
            print(f"❌ 尝试 {attempt + 1} 失败: {str(e)}")
            if os.path.exists(temp_file.name):
                os.unlink(temp_file.name)
            
            if attempt < max_retries - 1:
                wait_time = 2 ** attempt
                print(f"等待 {wait_time} 秒后重试...")
                await asyncio.sleep(wait_time)
            else:
                raise e
    
    # 所有重试都失败
    raise Exception(f"TTS生成失败，重试{max_retries}次后仍然失败")

async def generate_speech_fallback(text, voice):
    """备用TTS函数，使用不同的参数"""
    try:
        # 尝试不同的voice变体
        voices_to_try = [
            voice,
            voice.replace('Neural', 'MultilingualNeural') if 'Neural' in voice else voice,
            'zh-CN-XiaoxiaoNeural',  # 回退到晓晓
            'zh-CN-YunxiNeural',     # 回退到云希
        ]
        
        # 去重
        voices_to_try = list(dict.fromkeys(voices_to_try))
        
        for v in voices_to_try:
            print(f"🔧 尝试备用语音: {v}")
            try:
                return await generate_speech_async(text, v)
            except Exception as e:
                print(f"备用语音 {v} 也失败: {str(e)}")
                continue
        
        raise Exception("所有语音都失败了")
    except Exception as e:
        raise Exception(f"备用方案也失败: {str(e)}")

# ==================== 主TTS端点 ====================
@app.route('/tts', methods=['POST'])
def tts_endpoint():
    """
    主TTS端点 - 优化等待机制
    """
    start_time = time.time()
    request_id = f"req_{int(time.time() * 1000)}"
    
    # 在函数开始处声明全局变量
    global current_client, last_request_time
    
    try:
        # 获取请求数据
        data = request.json or {}
        text = data.get('text', '').strip()
        voice = data.get('voice', 'zh-CN-XiaoyiNeural')  # 默认晓伊
        client_id = data.get('client_id', request.remote_addr)
        max_wait = data.get('max_wait', 30)  # 增加到30秒
        
        if not text:
            return jsonify({"error": "文本不能为空"}), 400
        
        print(f"📨 请求 {request_id} 来自 {client_id}: {text[:30]}... (语音: {voice})")
        
        # 检查缓存
        cache_key = get_cache_key(text, voice)
        if cache_key in speech_cache:
            audio_data = speech_cache[cache_key]
            print(f"✅ 缓存命中 {request_id}")
            
            response = Response(
                audio_data,
                mimetype='audio/mp3',
                headers={
                    'X-Cache': 'HIT',
                    'X-Processing-Time': f'{(time.time() - start_time):.3f}',
                    'X-Request-ID': request_id
                }
            )
            return response
        
        # 改进的等待机制
        wait_start = time.time()
        acquired = False
        
        # 显示当前状态
        print(f"🔄 等待处理锁... (当前客户端: {current_client}, 等待时间: {max_wait}s)")
        
        while time.time() - wait_start < max_wait:
            if processing_lock.acquire(blocking=False):
                acquired = True
                print(f"🔒 获得锁 {request_id} (等待了 {time.time() - wait_start:.1f} 秒)")
                break
            
            # 显示等待状态
            elapsed = time.time() - wait_start
            if elapsed > 5 and elapsed % 5 < 0.1:  # 每5秒显示一次状态
                print(f"⏳ {request_id} 仍在等待... ({elapsed:.1f}/{max_wait}s)")
            
            time.sleep(0.5)  # 增加等待间隔
        
        if not acquired:
            print(f"⏳ 请求 {request_id} 等待超时")
            return jsonify({
                "error": "服务器忙",
                "message": "请稍后重试",
                "suggested_wait": 3.0,
                "estimated_busy_time": last_request_time,
                "current_client": current_client,
                "request_id": request_id
            }), 429
        
        try:
            # 标记为处理中
            current_client = client_id
            last_request_time = time.time()
            
            print(f"🔧 开始处理 {request_id}")
            
            # 尝试生成语音，如果失败则使用备用方案
            try:
                audio_data = asyncio.run(generate_speech_async(text, voice))
            except Exception as e:
                print(f"❌ 主方案失败，尝试备用方案: {str(e)}")
                try:
                    audio_data = asyncio.run(generate_speech_fallback(text, voice))
                except Exception as fallback_error:
                    print(f"❌ 备用方案也失败: {str(fallback_error)}")
                    raise fallback_error
            
            # 缓存结果
            if len(speech_cache) >= CACHE_SIZE:
                oldest_key = list(speech_cache.keys())[0]
                speech_cache.pop(oldest_key)
            speech_cache[cache_key] = audio_data
            
            processing_time = time.time() - start_time
            print(f"✅ 完成 {request_id} ({processing_time:.2f}s)")
            
            # 创建响应
            response = Response(
                audio_data,
                mimetype='audio/mp3',
                headers={
                    'X-Cache': 'MISS',
                    'X-Processing-Time': f'{processing_time:.3f}',
                    'X-Text-Length': str(len(text)),
                    'X-Request-ID': request_id,
                    'X-Voice-Used': voice,
                    'X-Audio-Duration-Estimate': str(len(text) / 5),
                    'X-Suggested-Next-Wait': '1.0'
                }
            )
            
            return response
            
        except Exception as e:
            print(f"❌ 处理失败 {request_id}: {str(e)}")
            import traceback
            traceback.print_exc()
            return jsonify({
                "error": str(e),
                "message": "语音生成失败，请检查文本和语音参数",
                "request_id": request_id
            }), 500
            
        finally:
            # 释放锁
            processing_lock.release()
            current_client = None
            print(f"🔓 释放锁 {request_id}")
            
    except Exception as e:
        print(f"❌ 全局错误 {request_id}: {str(e)}")
        import traceback
        traceback.print_exc()
        return jsonify({"error": "服务器内部错误", "details": str(e)}), 500

# ==================== 批量TTS端点 ====================
@app.route('/tts/batch', methods=['POST'])
def tts_batch():
    """
    批量TTS - 客户端应使用这个端点
    """
    try:
        data = request.json or {}
        sentences = data.get('sentences', [])
        voice = data.get('voice', 'zh-CN-XiaoyiNeural')  # 默认晓伊
        client_id = data.get('client_id', request.remote_addr)
        
        if not sentences:
            return jsonify({"error": "句子列表不能为空"}), 400
        
        print(f"📦 批量请求 {len(sentences)} 句话来自 {client_id}")
        
        results = []
        
        for i, text in enumerate(sentences):
            if not text.strip():
                continue
                
            request_id = f"batch_{i+1}_{int(time.time() * 1000)}"
            print(f"  🎯 处理第 {i+1}/{len(sentences)} 句: {text[:30]}...")
            
            # 为每个句子单独调用TTS（会按顺序处理）
            response = tts_endpoint_internal(text.strip(), voice, client_id, request_id)
            
            if isinstance(response, Response):
                # 成功
                audio_data = response.get_data()
                results.append({
                    'index': i,
                    'success': True,
                    'text': text[:50] + "..." if len(text) > 50 else text,
                    'audio_size': len(audio_data),
                    'request_id': request_id
                })
            else:
                # 失败
                results.append({
                    'index': i,
                    'success': False,
                    'text': text[:50] + "..." if len(text) > 50 else text,
                    'error': response[0].get_json().get('error', '未知错误'),
                    'request_id': request_id
                })
        
        return jsonify({
            'success': True,
            'total': len(sentences),
            'processed': len([r for r in results if r['success']]),
            'failed': len([r for r in results if not r['success']]),
            'results': results
        })
        
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/tts/batch_with_audio', methods=['POST'])
def tts_batch_with_audio():
    """
    批量TTS - 返回音频数据
    """
    try:
        data = request.json or {}
        sentences = data.get('sentences', [])
        voice = data.get('voice', 'zh-CN-XiaoyiNeural')
        client_id = data.get('client_id', request.remote_addr)
        
        if not sentences:
            return jsonify({"error": "句子列表不能为空"}), 400
        
        print(f"📦 批量请求（带音频）{len(sentences)} 句话来自 {client_id}")
        
        results = []
        
        for i, text in enumerate(sentences):
            if not text.strip():
                continue
                
            request_id = f"batch_audio_{i+1}_{int(time.time() * 1000)}"
            print(f"  🎯 处理第 {i+1}/{len(sentences)} 句: {text[:30]}...")
            
            # 为每个句子单独调用TTS
            response = tts_endpoint_internal(text.strip(), voice, client_id, request_id)
            
            if isinstance(response, Response):
                # 成功，获取音频数据
                audio_data = response.get_data()
                results.append({
                    'index': i,
                    'success': True,
                    'text': text[:50] + "..." if len(text) > 50 else text,
                    'audio_base64': base64.b64encode(audio_data).decode('utf-8'),
                    'audio_size': len(audio_data),
                    'request_id': request_id
                })
            else:
                # 失败
                results.append({
                    'index': i,
                    'success': False,
                    'text': text[:50] + "..." if len(text) > 50 else text,
                    'error': response[0].get_json().get('error', '未知错误'),
                    'request_id': request_id
                })
        
        return jsonify({
            'success': True,
            'total': len(sentences),
            'processed': len([r for r in results if r['success']]),
            'failed': len([r for r in results if not r['success']]),
            'results': results,
            'format_note': '音频数据为base64编码的MP3文件'
        })
        
    except Exception as e:
        return jsonify({"error": str(e)}), 500

def tts_endpoint_internal(text, voice, client_id, request_id):
    """tts_endpoint的内部版本，用于批量处理"""
    start_time = time.time()
    
    # 在函数开始处声明全局变量
    global current_client, last_request_time
    
    # 添加默认语音
    if not voice:
        voice = 'zh-CN-XiaoyiNeural'
    
    try:
        # 检查缓存
        cache_key = get_cache_key(text, voice)
        if cache_key in speech_cache:
            audio_data = speech_cache[cache_key]
            return Response(
                audio_data,
                mimetype='audio/mp3',
                headers={
                    'X-Cache': 'HIT',
                    'X-Processing-Time': f'{(time.time() - start_time):.3f}',
                    'X-Request-ID': request_id
                }
            )
        
        # 等待锁（最长30秒）
        wait_start = time.time()
        acquired = False
        
        while time.time() - wait_start < 30:
            if processing_lock.acquire(blocking=False):
                acquired = True
                break
            time.sleep(0.5)  # 增加等待间隔
        
        if not acquired:
            return jsonify({
                "error": "处理超时",
                "message": "服务器忙，请重试此句子",
                "request_id": request_id
            }), 429
        
        try:
            # 标记为处理中
            current_client = client_id
            last_request_time = time.time()
            
            # 尝试生成语音，如果失败则使用备用方案
            try:
                audio_data = asyncio.run(generate_speech_async(text, voice))
            except Exception as e:
                print(f"❌ 主方案失败，尝试备用方案: {str(e)}")
                audio_data = asyncio.run(generate_speech_fallback(text, voice))
            
            # 缓存
            if len(speech_cache) >= CACHE_SIZE:
                oldest_key = list(speech_cache.keys())[0]
                speech_cache.pop(oldest_key)
            speech_cache[cache_key] = audio_data
            
            return Response(
                audio_data,
                mimetype='audio/mp3',
                headers={
                    'X-Cache': 'MISS',
                    'X-Processing-Time': f'{(time.time() - start_time):.3f}',
                    'X-Request-ID': request_id,
                    'X-Voice-Used': voice
                }
            )
            
        finally:
            processing_lock.release()
            current_client = None
            
    except Exception as e:
        print(f"❌ 内部错误 {request_id}: {str(e)}")
        return jsonify({"error": str(e)}), 500

# ==================== 客户端JavaScript助手 ====================
@app.route('/client/tts.js')
def client_tts_js():
    """智能客户端JS - 实际能播放音频的版本"""
    return '''
// 智能TTS客户端 - 实际能播放音频
class ReliableTTSClient {
    constructor(baseUrl = 'http://localhost:8080') {
        this.baseUrl = baseUrl;
        this.clientId = 'client_' + Math.random().toString(36).substr(2, 9);
        this.maxRetries = 3;
        this.retryDelay = 500;
        this.defaultVoice = 'zh-CN-XiaoyiNeural';
        this.currentAudio = null;
        
        console.log(`可靠TTS客户端初始化: ${this.clientId} (默认语音: ${this.defaultVoice})`);
    }
    
    // 播放单句话（自动重试）- 实际能播放音频
    async speak(text, voice = this.defaultVoice) {
        for (let attempt = 0; attempt < this.maxRetries; attempt++) {
            try {
                const response = await fetch(this.baseUrl + '/tts', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({
                        text: text,
                        voice: voice,
                        client_id: this.clientId,
                        max_wait: 30  // 增加等待时间
                    })
                });
                
                if (response.status === 429) {
                    const errorData = await response.json();
                    const waitTime = errorData.suggested_wait || 3.0;
                    console.log(`⏳ 服务器忙，等待 ${waitTime}秒后重试 (尝试 ${attempt + 1}/${this.maxRetries})`);
                    await this._sleep(waitTime * 1000);
                    continue;
                }
                
                if (response.status === 500) {
                    console.log(`🔄 服务器内部错误，重试中 (尝试 ${attempt + 1}/${this.maxRetries})`);
                    await this._sleep(this.retryDelay * (attempt + 1));
                    continue;
                }
                
                if (!response.ok) {
                    throw new Error(`HTTP ${response.status}`);
                }
                
                const audioBlob = await response.blob();
                const success = await this._playAudio(audioBlob);
                return success;
                
            } catch (error) {
                console.error(`尝试 ${attempt + 1} 失败:`, error.message);
                if (attempt === this.maxRetries - 1) {
                    console.error(`所有重试失败: "${text.substring(0, 30)}..."`);
                    return false;
                }
                await this._sleep(this.retryDelay * (attempt + 1));
            }
        }
        return false;
    }
    
    // 播放多句话（实际会播放音频）
    async speakAll(sentences, voice = this.defaultVoice) {
        console.log(`开始播放 ${sentences.length} 句话`);
        
        const results = [];
        
        for (let i = 0; i < sentences.length; i++) {
            const text = sentences[i];
            console.log(`播放第 ${i + 1}/${sentences.length} 句: ${text.substring(0, 30)}...`);
            
            const success = await this.speak(text, voice);
            results.push({
                index: i,
                success: success,
                text: text
            });
            
            // 等待一下，避免太快
            await this._sleep(300);
        }
        
        console.log(`播放完成: ${results.filter(r => r.success).length}/${sentences.length} 成功`);
        return {
            success: true,
            total: sentences.length,
            processed: results.filter(r => r.success).length,
            failed: results.filter(r => !r.success).length,
            results: results
        };
    }
    
    // 播放音频（实际播放）- 修复版
    async _playAudio(audioBlob) {
        return new Promise((resolve) => {
            // 停止当前播放
            if (this.currentAudio) {
                this.currentAudio.pause();
                this.currentAudio = null;
            }
            
            const audioUrl = URL.createObjectURL(audioBlob);
            const audio = new Audio(audioUrl);
            this.currentAudio = audio;
            
            // 设置事件处理
            const cleanup = () => {
                URL.revokeObjectURL(audioUrl);
                this.currentAudio = null;
            };
            
            audio.onended = () => {
                cleanup();
                console.log('✅ 音频播放完成');
                resolve(true);
            };
            
            audio.onerror = (error) => {
                console.error('❌ 音频播放错误:', error);
                cleanup();
                resolve(false);
            };
            
            // 直接播放，不需要等待canplaythrough
            audio.play().then(() => {
                console.log('▶️ 音频开始播放');
            }).catch(error => {
                console.error('❌ 播放失败:', error);
                cleanup();
                resolve(false);
            });
        });
    }
    
    // 使用批量端点播放
    async speakAllBatch(sentences, voice = this.defaultVoice) {
        console.log(`批量播放 ${sentences.length} 句话`);
        
        try {
            const response = await fetch(this.baseUrl + '/tts/batch_with_audio', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({
                    sentences: sentences,
                    voice: voice,
                    client_id: this.clientId
                })
            });
            
            if (!response.ok) {
                throw new Error(`批量请求失败: ${response.status}`);
            }
            
            const result = await response.json();
            console.log(`批量处理结果: ${result.processed}/${result.total} 成功`);
            
            // 按顺序播放成功的音频
            for (const item of result.results) {
                if (item.success) {
                    console.log(`播放第 ${item.index + 1} 句: ${item.text}`);
                    
                    // 解码base64音频数据并播放
                    const audioBlob = this._base64ToBlob(item.audio_base64, 'audio/mp3');
                    await this._playAudio(audioBlob);
                    
                    // 等待播放完成
                    await this._sleep(300);
                } else {
                    console.warn(`第 ${item.index + 1} 句失败: ${item.error}`);
                }
            }
            
            return result;
            
        } catch (error) {
            console.error('批量播放失败:', error);
            
            // 降级：逐句播放
            console.log('降级为逐句播放...');
            return await this.speakAll(sentences, voice);
        }
    }
    
    // base64转Blob
    _base64ToBlob(base64, mimeType) {
        const byteCharacters = atob(base64);
        const byteNumbers = new Array(byteCharacters.length);
        
        for (let i = 0; i < byteCharacters.length; i++) {
            byteNumbers[i] = byteCharacters.charCodeAt(i);
        }
        
        const byteArray = new Uint8Array(byteNumbers);
        return new Blob([byteArray], { type: mimeType });
    }
    
    // 工具函数
    _sleep(ms) {
        return new Promise(resolve => setTimeout(resolve, ms));
    }
    
    // 停止播放
    stop() {
        if (this.currentAudio) {
            this.currentAudio.pause();
            this.currentAudio = null;
            console.log('⏹️ 播放已停止');
        }
    }
    
    // 设置默认语音
    setDefaultVoice(voice) {
        this.defaultVoice = voice;
        console.log(`默认语音已设置为: ${voice}`);
    }
    
    // 获取状态
    getStatus() {
        return {
            clientId: this.clientId,
            defaultVoice: this.defaultVoice,
            isPlaying: !!this.currentAudio
        };
    }
}

// 全局实例
window.ttsClient = new ReliableTTSClient();
'''

# ==================== 调试和管理端点 ====================
@app.route('/health', methods=['GET'])
def health():
    return jsonify({
        'status': 'ok',
        'current_client': current_client,
        'last_request': time.time() - last_request_time if last_request_time else None,
        'cache_size': len(speech_cache),
        'timestamp': time.time(),
        'default_voice': 'zh-CN-XiaoyiNeural'
    })

@app.route('/debug/status', methods=['GET'])
def debug_status():
    """调试端点，显示详细状态"""
    import threading
    return jsonify({
        'status': {
            'lock_locked': processing_lock.locked(),
            'current_client': current_client,
            'last_request_time': last_request_time,
            'time_since_last': time.time() - last_request_time if last_request_time else None,
            'cache_size': len(speech_cache),
            'thread_info': {
                'active_count': threading.active_count(),
                'current_thread': threading.current_thread().name
            },
            'timestamp': time.time()
        }
    })

@app.route('/debug/test_tts', methods=['GET'])
def debug_test_tts():
    """测试TTS功能是否正常"""
    test_text = request.args.get('text', '这是一个测试')
    test_voice = request.args.get('voice', 'zh-CN-XiaoyiNeural')
    
    try:
        print(f"🧪 测试TTS: voice={test_voice}, text={test_text}")
        audio_data = asyncio.run(generate_speech_async(test_text, test_voice))
        
        return Response(
            audio_data,
            mimetype='audio/mp3',
            headers={
                'Content-Disposition': f'attachment; filename="test_{test_voice}.mp3"',
                'X-Test-Result': 'SUCCESS',
                'X-File-Size': str(len(audio_data))
            }
        )
    except Exception as e:
        print(f"🧪 测试失败: {str(e)}")
        import traceback
        traceback.print_exc()
        return jsonify({
            'test_result': 'FAILED',
            'error': str(e),
            'text': test_text,
            'voice': test_voice
        }), 500

@app.route('/flush_cache', methods=['POST'])
def flush_cache():
    """强制清除所有缓存"""
    global speech_cache
    cache_size = len(speech_cache)
    speech_cache.clear()
    return jsonify({
        'message': f'已清除所有缓存 ({cache_size} 个项目)',
        'cache_size': 0,
        'timestamp': time.time()
    })

@app.route('/voices', methods=['GET'])
def voices():
    return jsonify({
        'voices': {
            'zh-CN-XiaoyiNeural': '晓伊（女，默认）',
            'zh-CN-XiaoxiaoNeural': '晓晓（女）',
            'zh-CN-YunxiNeural': '云希（男）',
            'zh-CN-YunyangNeural': '云扬（男）',
            'zh-CN-liaoning-XiaobeiNeural': '晓北（女，东北话）',
            'zh-CN-XiaohanNeural': '晓涵（女）',
            'zh-CN-XiaomoNeural': '晓墨（女）'
        },
        'default': 'zh-CN-XiaoyiNeural'
    })

@app.route('/config', methods=['GET'])
def config():
    """获取建议的客户端配置"""
    return jsonify({
        'suggestions': {
            'use_batch_endpoint': True,
            'max_retries': 3,
            'retry_delay_ms': 500,
            'max_wait_seconds': 30,
            'estimated_chars_per_second': 5,
            'batch_size_limit': 20,
            'default_voice': 'zh-CN-XiaoyiNeural'
        }
    })

# ==================== 测试页面 ====================
@app.route('/test/reliable')
def test_reliable():
    return '''
<!DOCTYPE html>
<html>
<head>
    <title>可靠TTS测试</title>
    <meta charset="utf-8">
    <style>
        body { font-family: Arial; padding: 20px; max-width: 800px; margin: auto; }
        .panel { background: #f5f5f5; padding: 20px; border-radius: 10px; margin: 20px 0; }
        button { padding: 10px 15px; margin: 5px; border-radius: 5px; border: none; cursor: pointer; }
        .btn-primary { background: #4CAF50; color: white; }
        .btn-secondary { background: #2196F3; color: white; }
        .btn-warning { background: #ff9800; color: white; }
        textarea { width: 100%; height: 100px; padding: 10px; font-size: 14px; }
        .log { background: #1a1a1a; color: #fff; padding: 15px; border-radius: 5px; 
               font-family: 'Courier New', monospace; font-size: 12px; 
               max-height: 300px; overflow-y: auto; }
        .status { display: inline-block; padding: 3px 10px; border-radius: 15px; 
                  font-size: 12px; margin: 0 10px; }
        .status-idle { background: #4CAF50; }
        .status-busy { background: #f44336; }
        .sentence { padding: 5px; margin: 3px 0; border-left: 3px solid #2196F3; }
        .sentence-success { border-color: #4CAF50; background: #e8f5e9; }
        .sentence-failed { border-color: #f44336; background: #ffebee; }
    </style>
</head>
<body>
    <h1>🔊 可靠TTS测试 - 确保能播放音频</h1>
    
    <div class="panel">
        <h3>控制面板</h3>
        <div>
            <textarea id="textInput">这是第一句话。这是第二句话。这是第三句话。这是第四句话。这是第五句话。</textarea>
        </div>
        
        <div>
            <label>语音:</label>
            <select id="voiceSelect">
                <option value="zh-CN-XiaoyiNeural" selected>晓伊（默认）</option>
                <option value="zh-CN-XiaoxiaoNeural">晓晓</option>
                <option value="zh-CN-YunxiNeural">云希</option>
            </select>
            
            <span id="statusIndicator" class="status status-idle">就绪</span>
        </div>
        
        <div>
            <button class="btn-primary" onclick="startSequentialTest()">顺序测试</button>
            <button class="btn-secondary" onclick="startBatchTest()">批量测试</button>
            <button class="btn-warning" onclick="startSimpleTest()">简单测试</button>
            <button onclick="stopPlayback()">停止播放</button>
            <button onclick="clearAll()">清除</button>
        </div>
    </div>
    
    <div class="panel">
        <h3>句子状态</h3>
        <div id="sentencesStatus">
            <!-- 句子状态将在这里显示 -->
        </div>
    </div>
    
    <div class="panel">
        <h3>执行日志</h3>
        <div class="log" id="executionLog"></div>
    </div>
    
    <!-- 引入可靠客户端 -->
    <script src="/client/tts.js"></script>
    
    <script>
        let ttsClient = null;
        let logs = [];
        let sentences = [];
        
        function addLog(message, type = 'info') {
            const now = new Date().toLocaleTimeString();
            const colors = {
                info: '#ffffff',
                success: '#4CAF50',
                warning: '#ff9800',
                error: '#f44336'
            };
            const entry = `<span style="color: ${colors[type] || '#ffffff'}">[${now}] ${message}</span>`;
            logs.push(entry);
            if (logs.length > 50) logs.shift();
            
            document.getElementById('executionLog').innerHTML = logs.join('<br>');
            document.getElementById('executionLog').scrollTop = document.getElementById('executionLog').scrollHeight;
        }
        
        function updateStatus(isBusy) {
            const statusEl = document.getElementById('statusIndicator');
            statusEl.textContent = isBusy ? '处理中...' : '就绪';
            statusEl.className = isBusy ? 'status status-busy' : 'status status-idle';
        }
        
        function updateSentenceStatus(index, success, message = '') {
            const container = document.getElementById('sentencesStatus');
            let sentenceEl = document.getElementById(`sentence-${index}`);
            
            if (!sentenceEl) {
                sentenceEl = document.createElement('div');
                sentenceEl.id = `sentence-${index}`;
                sentenceEl.className = 'sentence';
                container.appendChild(sentenceEl);
            }
            
            sentenceEl.className = `sentence ${success ? 'sentence-success' : 'sentence-failed'}`;
            sentenceEl.innerHTML = `<strong>句子 ${index + 1}:</strong> ${sentences[index].substring(0, 30)}... 
                                  <span style="color: ${success ? '#4CAF50' : '#f44336'}">${message}</span>`;
        }
        
        async function startSequentialTest() {
            if (!ttsClient) {
                ttsClient = new ReliableTTSClient();
                addLog('可靠TTS客户端已初始化', 'success');
            }
            
            const text = document.getElementById('textInput').value;
            const voice = document.getElementById('voiceSelect').value;
            sentences = text.split(/[。.!?]/).filter(s => s.trim()).slice(0, 5);
            
            addLog(`开始顺序测试 ${sentences.length} 句话 (语音: ${voice})`, 'info');
            updateStatus(true);
            
            // 清空状态显示
            document.getElementById('sentencesStatus').innerHTML = '';
            
            // 逐句处理
            for (let i = 0; i < sentences.length; i++) {
                addLog(`处理第 ${i + 1}/${sentences.length} 句`, 'info');
                updateSentenceStatus(i, false, '处理中...');
                
                try {
                    const success = await ttsClient.speak(sentences[i], voice);
                    
                    if (success) {
                        addLog(`✅ 第 ${i + 1} 句成功`, 'success');
                        updateSentenceStatus(i, true, '✓ 成功');
                    } else {
                        addLog(`❌ 第 ${i + 1} 句失败`, 'error');
                        updateSentenceStatus(i, false, '✗ 失败');
                    }
                    
                } catch (error) {
                    addLog(`❌ 第 ${i + 1} 句异常: ${error.message}`, 'error');
                    updateSentenceStatus(i, false, `✗ 异常: ${error.message}`);
                }
                
                // 短暂间隔
                await sleep(300);
            }
            
            addLog('顺序测试完成', 'success');
            updateStatus(false);
        }
        
        async function startBatchTest() {
            if (!ttsClient) {
                ttsClient = new ReliableTTSClient();
                addLog('可靠TTS客户端已初始化', 'success');
            }
            
            const text = document.getElementById('textInput').value;
            const voice = document.getElementById('voiceSelect').value;
            sentences = text.split(/[。.!?]/).filter(s => s.trim()).slice(0, 5);
            
            addLog(`开始批量测试 ${sentences.length} 句话`, 'info');
            updateStatus(true);
            
            // 清空状态显示
            document.getElementById('sentencesStatus').innerHTML = '';
            
            try {
                // 使用批量端点
                const result = await ttsClient.speakAllBatch(sentences, voice);
                
                addLog(`批量处理完成: ${result.processed}/${result.total} 成功`, 
                       result.failed > 0 ? 'warning' : 'success');
                
                // 显示每个句子的结果
                result.results.forEach((item, index) => {
                    updateSentenceStatus(item.index || index, item.success, 
                                       item.success ? '✓ 成功' : `✗ ${item.error || '失败'}`);
                });
                
            } catch (error) {
                addLog(`批量测试失败: ${error.message}`, 'error');
            }
            
            updateStatus(false);
        }
        
        async function startSimpleTest() {
            // 最简单的测试
            const text = document.getElementById('textInput').value.split('。')[0] || '测试';
            const voice = document.getElementById('voiceSelect').value;
            
            addLog(`简单测试: "${text}" (语音: ${voice})`, 'info');
            
            try {
                const response = await fetch('/tts', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({
                        text: text,
                        voice: voice,
                        max_wait: 30
                    })
                });
                
                if (response.ok) {
                    const blob = await response.blob();
                    const url = URL.createObjectURL(blob);
                    const audio = new Audio(url);
                    
                    audio.onended = () => {
                        URL.revokeObjectURL(url);
                        addLog('✅ 播放完成', 'success');
                    };
                    
                    audio.play().then(() => {
                        addLog('▶️ 正在播放...', 'success');
                    }).catch(error => {
                        addLog(`❌ 播放失败: ${error.message}`, 'error');
                        alert('点击页面任意位置后重试播放');
                    });
                } else {
                    const error = await response.json();
                    addLog(`❌ 请求失败: ${error.error || response.status}`, 'error');
                }
            } catch (error) {
                addLog(`❌ 错误: ${error.message}`, 'error');
            }
        }
        
        function stopPlayback() {
            if (ttsClient) {
                ttsClient.stop();
                addLog('⏹️ 停止播放', 'info');
            }
            
            // 停止所有音频元素
            const audios = document.querySelectorAll('audio');
            audios.forEach(audio => audio.pause());
        }
        
        function clearAll() {
            logs = [];
            document.getElementById('executionLog').innerHTML = '';
            document.getElementById('sentencesStatus').innerHTML = '';
            addLog('已清除所有日志和状态', 'info');
            updateStatus(false);
        }
        
        function sleep(ms) {
            return new Promise(resolve => setTimeout(resolve, ms));
        }
        
        // 页面加载
        window.addEventListener('load', () => {
            ttsClient = new ReliableTTSClient();
            addLog('页面加载完成，可靠TTS客户端已就绪', 'success');
            updateStatus(false);
            
            // 设置默认语音选择
            document.getElementById('voiceSelect').value = 'zh-CN-XiaoyiNeural';
            
            // 获取服务器配置
            fetch('/config')
                .then(r => r.json())
                .then(config => {
                    addLog(`服务器建议最大等待时间: ${config.suggestions.max_wait_seconds}秒`, 'info');
                });
            
            // 页面点击事件，解决音频自动播放问题
            document.addEventListener('click', function() {
                console.log('页面被点击，音频自动播放权限已激活');
            });
        });
    </script>
</body>
</html>
'''

@app.route('/test/simple')
def test_simple():
    """最简单的测试页面"""
    return '''
<!DOCTYPE html>
<html>
<head>
    <title>简单TTS测试</title>
    <meta charset="utf-8">
    <style>
        body { font-family: Arial; padding: 20px; }
        button { padding: 10px 20px; margin: 10px; font-size: 16px; }
        textarea { width: 100%; height: 100px; font-size: 14px; padding: 10px; }
        .log { background: #f0f0f0; padding: 10px; margin: 10px 0; }
    </style>
</head>
<body>
    <h1>简单TTS测试</h1>
    
    <textarea id="textInput">这是一个测试句子。</textarea>
    <br>
    
    <button onclick="testPlay()">测试播放</button>
    <button onclick="testVoice()">测试晓伊语音</button>
    <button onclick="stopPlay()">停止</button>
    
    <div class="log" id="log"></div>
    
    <script>
        function log(msg) {
            document.getElementById('log').innerHTML += new Date().toLocaleTimeString() + ': ' + msg + '<br>';
        }
        
        async function testPlay() {
            const text = document.getElementById('textInput').value || '测试';
            log('测试: ' + text);
            
            try {
                const response = await fetch('/tts', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({
                        text: text,
                        voice: 'zh-CN-XiaoyiNeural',
                        max_wait: 30
                    })
                });
                
                if (response.ok) {
                    log('✅ 请求成功');
                    const blob = await response.blob();
                    const url = URL.createObjectURL(blob);
                    const audio = new Audio(url);
                    
                    audio.onended = () => {
                        URL.revokeObjectURL(url);
                        log('✅ 播放完成');
                    };
                    
                    audio.play().then(() => {
                        log('▶️ 正在播放...');
                    }).catch(error => {
                        log('❌ 播放失败: ' + error.message);
                    });
                } else {
                    log('❌ 请求失败: ' + response.status);
                }
            } catch (error) {
                log('❌ 错误: ' + error.message);
            }
        }
        
        async function testVoice() {
            log('测试晓伊语音...');
            
            try {
                const response = await fetch('/debug/test_tts?text=这是晓伊语音测试&voice=zh-CN-XiaoyiNeural');
                
                if (response.ok) {
                    log('✅ 晓伊语音测试成功');
                    const blob = await response.blob();
                    const url = URL.createObjectURL(blob);
                    const audio = new Audio(url);
                    
                    audio.onended = () => {
                        URL.revokeObjectURL(url);
                        log('✅ 晓伊语音播放完成');
                    };
                    
                    audio.play().then(() => {
                        log('▶️ 正在播放晓伊语音...');
                    }).catch(error => {
                        log('❌ 播放失败: ' + error.message);
                    });
                } else {
                    log('❌ 晓伊语音测试失败');
                }
            } catch (error) {
                log('❌ 错误: ' + error.message);
            }
        }
        
        function stopPlay() {
            const audios = document.querySelectorAll('audio');
            audios.forEach(audio => audio.pause());
            log('⏹️ 停止播放');
        }
        
        // 解决自动播放问题
        document.addEventListener('click', function() {
            console.log('点击页面激活音频播放');
        });
    </script>
</body>
</html>
'''

if __name__ == '__main__':
    print("""
    🎯 Edge TTS 可靠版本启动中...
    
    📍 服务地址: http://localhost:8080
    📍 健康检查: http://localhost:8080/health
    📍 测试页面: http://localhost:8080/test/reliable
    📍 简单测试: http://localhost:8080/test/simple
    📍 调试状态: http://localhost:8080/debug/status
    📍 清除缓存: POST http://localhost:8080/flush_cache
    
    🔧 核心特性:
      • 默认语音: 晓伊 (zh-CN-XiaoyiNeural)
      • 自动重试机制（最多3次）
      • 备用语音方案
      • 智能缓存系统
      • 长等待时间（30秒）
      • 详细的错误处理
    
    🎯 解决问题:
      1. 429 Too Many Requests - 增加等待时间
      2. No audio was received - 增加重试和备用方案
      3. 语音不播放 - 修复客户端播放逻辑
      4. 默认语音设置 - 改为晓伊
    
    按 Ctrl+C 停止服务
    """)
    
    app.run(
        host='0.0.0.0',
        port=8080,
        debug=False,
        threaded=True
    )